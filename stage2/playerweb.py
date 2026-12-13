# -*- coding: utf-8 -*-
"""Панель ИГРОКА (отдельно от админской webui.py, свой порт — по умолчанию 80).

Вход — ником и игровым паролем (``code`` из user<N>.json, те же данные, что
в игре). Пароль сравнивается на сервере и наружу не отдаётся. Игрок видит
только своё (профиль, инвентарь, исследования, свой клан) и общие агрегаты
(статус сервера, рейтинги). Всё только на чтение — ничего в файлы мира не пишет.

Запускается потоком внутри supervisor.py, если ``playerweb.enabled``.
``playerweb.allowed_nets`` пусто = пускать всех (панель для игроков).
HTTPS — ``playerweb.https``: либо TLS на обратном прокси (он шлёт
X-Forwarded-Proto, прокси — в ``trusted_proxies``), либо ``builtin`` — свой
сертификат Let's Encrypt (acmecert.py) и порт 443; в обоих случаях
http → https://<домен>.
"""
import hashlib
import html
import http.cookies
import re
import collections
import gc
import math
import json
import logging
import os
import pickle
import secrets
import ssl
import threading
import time
import urllib.parse
import zlib
from datetime import datetime
from http.server import ThreadingHTTPServer

import acmecert
import activity
import authguard
import game_i18n
import players
from webui import GM_ONLY, _Handler, _cip, _ip_allowed, _parse_nets


class _TLSHandler(_Handler):
    """Тот же обработчик, но TLS-рукопожатие — в потоке запроса (не в accept),
    с таймаутом: зависший клиент не держит сервер."""
    timeout = 60

    def setup(self):
        self.request.settimeout(self.timeout)
        self.request.do_handshake()
        self._tls = True
        super().setup()


class _TLSServer(ThreadingHTTPServer):
    daemon_threads = True
    ctx = None                  # ssl.SSLContext; меняется на лету при продлении сертификата

    def get_request(self):
        sock, addr = self.socket.accept()
        return self.ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, request, client_address):
        # обрывы рукопожатия (сканеры, старые клиенты, http на 443) — норма, не трейсбек
        logging.debug("playerweb https: ошибка соединения с %s", client_address[0], exc_info=True)

SESSION_TTL = 12 * 3600
REMEMBER_TTL = 30 * 86400    # «Запомнить меня»: токен на 30 дней, на диске — только его хэш
REMEMBER_RECHECK = 60        # как часто сверять, не сменил ли игрок пароль в игре
LEADERS_CACHE_SEC = 300
FOG_RADIUS = 20            # клеток: видно вокруг персонажа и вокруг своих участков
FOG_RGB = (22, 25, 31)
SAMPLE_SEC = 120           # фоновый цикл: где бывали онлайн-игроки (открытые места карты)
PREWARM_SEC = 60           # прогрев: заново считаем карты/сундуки/рынок только если игра пересохранила файлы
PREWARM_SETS_SEC = 600     # как часто пересобирать список карт всех игроков (чтение всех user*.json)
PERSONAL_SEC = 240         # карточка и «Где лежит» тех, кто заходил в панель, — заранее
PERSONAL_TTL = 300         # сколько живёт своя карточка/«Где лежит» (дальше — по кнопке «Пересчитать» или фоном)
JOB_WAIT = 1.2             # столько запрос ждёт расчёта сам; дольше — отдаём номер задачи, клиент следит за ходом
JOB_KEEP = 600             # готовый результат задачи, который клиент не забрал, живёт столько
PERSONAL_SWR = 86400       # своё старше TTL, но моложе суток: отдаём сразу с пометкой и считаем заново в фоне
DISK_SAVE_SEC = 120        # кэш панели на диск (cache/playerweb) — не чаще, чем раз в N с
DISK_VER = 2
DISK_CHUNK = 500           # большой список (хранилища карты) пишем/читаем кусками — не держим GIL секундами
NO_JOB = {"item-icons", "item-icons-png", "my-map-image", "chat", "track", "planet-chat"}   # быстрые или не JSON
PCHAT_EVERY = 2            # комментарии к планете: не чаще раза в N с на игрока
PCHAT_MAX = 500            # длина сообщения
REFRESH_EVERY = 30         # кнопка «Пересчитать»: не чаще раза в N с на игрока
HISTORY_SEC = 3600         # почасовой снимок уровня/рейтинга/техов всех игроков для «Моей истории»
MARKET_CACHE_SEC = 300
SERVER_SUMMARY_SEC = 600
PRICE_SNAPSHOT_SEC = 3600   # снимок цен рынка для «Истории цен» — раз в час    # главная и «Сервер» — одна сводка на всех, пересчёт в фоне      # полный проход по картам — десятки секунд, считаем в фоне


def _epoch(ts):
    """Время из журналов: игра пишет «24.09.2026 12:00:00», панель — «2026-09-24 12:00:00»."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(str(ts), fmt).timestamp()
        except ValueError:
            continue
    return 0.0


# ---------------------------------------------------------------- английский
# Серверные ответы собираются на русском (players.* отдаёт подписи из русской
# локализации). Для lang=en ответ проходит через _tr: точные подписи (предметы,
# способности, роли, специализации, ветки техов, слова панели) и шаблоны
# (названия техов «A / B +1», «ветка · тир N», карты, магазины). Ники, кланы и
# тексты чата не переводятся — такие ключи пропускаются.
_TECH_FAMILY_EN = {
    "Строительство": "Building", "Мосты": "Bridges", "Лодки/амфибии": "Boats/amphibians", "Автомобили": "Cars",
    "Двигатели авто": "Car engines", "Танки": "Tanks", "Хранение": "Storage", "Верстаки/энергия": "Workbenches/energy",
    "Ракеты": "Rockets", "Ракетные двигатели": "Rocket engines", "Радары": "Radars", "Сборщики": "Collectors",
    "Кислород/скафандры": "Oxygen/space suits", "Броня": "Armor", "Оружие ближнее/резаки": "Melee weapons/cutters",
    "Стрелковое": "Firearms", "Тяжёлое оружие": "Heavy weapons", "Корабельные пушки": "Ship guns",
    "Топоры/пилы": "Axes/saws", "Кирки/буры": "Pickaxes/drills", "Лопаты": "Shovels", "Мотыги": "Hoes",
    "Медицина/добыча": "Medicine/mining", "Молоты/ремонт": "Hammers/repair", "Ускорители": "Boosters",
    "Клан": "Clan", "Клан·роботы": "Clan·robots", "Клан·процессоры": "Clan·processors",
    "Клан·модули PMR": "Clan·PMR modules", "Клан·пульт роботов": "Clan·robot console", "Эндгейм": "Endgame",
}
_WORDS_EN = {
    "Лидер": "Leader", "Офицер": "Officer", "Участник": "Member", "Капрал": "Corporal",
    "Бой": "Combat", "Производство": "Production", "Наука": "Science", "Фермерство": "Farming", "Пилот": "Pilot",
    "Космос": "Space", "терминал": "terminal", "магазин": "shop",
    "В стопке": "Stack", "Прочность": "Durability", "Урон": "Damage", "Скорость атаки": "Attack speed",
    "Дальность": "Range", "Атак": "Attacks", "Щит": "Shield", "Питательность": "Nutrition", "Сытость": "Satiety",
    "Энергия": "Energy", "Ускорение добычи": "Mining boost", "Добыча за удар": "Mining per hit",
    "Топливо двигателя": "Engine fuel", "Топливо": "Fuel", "Слотов транспорта": "Vehicle slots", "Одежда": "Clothes",
    "еда": "food", "ингредиент микстур": "mixture ingredient", "растение": "plant", "одежда": "clothes",
    "инструмент": "tool", "строится": "buildable", "оружие техники": "vehicle weapon",
    "на земле": "on the ground", "хранилище": "storage",
    "каталог мира не найден": "world folder not found", "нет такого предмета": "no such item",
    "нет доступа к этой карте": "no access to this map", "нет такого канала": "no such channel",
    "карта не нарисовалась": "map failed to render", "нет атласа иконок": "no icon atlas",
}
_KIND_EN = {"планета": "planet", "спутник": "satellite", "астероид": "asteroid", "станция": "station"}
_TR_SKIP = {"text", "nick", "to", "who", "owner", "clan", "clan_name", "ts", "first_seen", "where_raw"}
_TR_EXACT = None


def _tr_exact():
    global _TR_EXACT
    if _TR_EXACT is None:
        d = dict(_WORDS_EN)
        d.update(_TECH_FAMILY_EN)
        for slug, ru in players._ITEM_NAMES_RU.items():
            if game_i18n.ITEM_EN.get(slug):
                d.setdefault(ru, game_i18n.ITEM_EN[slug])
        for slug, ru in players._ABILITY_NAMES_RU.items():
            if game_i18n.ABILITY_EN.get(slug):
                d.setdefault(ru, game_i18n.ABILITY_EN[slug])
        for slug, ru in game_i18n.ITEM_INFO_RU.items():
            if game_i18n.ITEM_INFO_EN.get(slug):
                d.setdefault(ru, game_i18n.ITEM_INFO_EN[slug])
        _TR_EXACT = d
    return _TR_EXACT


_RX_KIND = re.compile(r"^(.*) \((планета|спутник|астероид|станция)\)$")
_RX_MAP = re.compile(r"^карта (\d+)$")
_RX_SHOP = re.compile(r"^магазин · (.+) · (-?\d+), (-?\d+)$")
_RX_TECH = re.compile(r"^([A-Za-z]+\d*) — (.+)$")
_RX_TIER = re.compile(r"^(.+) · тир (\d+)$")
_RX_PLUS = re.compile(r"^(.*?)( \+\d+)$")


def _tr_str(s):
    ex = _tr_exact()
    if s in ex:
        return ex[s]
    m = _RX_KIND.match(s)
    if m:
        return "%s (%s)" % (m.group(1), _KIND_EN[m.group(2)])
    m = _RX_MAP.match(s)
    if m:
        return "map " + m.group(1)
    m = _RX_SHOP.match(s)
    if m:
        return "shop · %s · %s, %s" % (_tr_str(m.group(1)), m.group(2), m.group(3))
    m = _RX_TECH.match(s)
    if m:
        return "%s — %s" % (m.group(1), _tr_str(m.group(2)))
    m = _RX_TIER.match(s)
    if m:
        fam = m.group(1)
        fam = _TECH_FAMILY_EN.get(fam) or (("branch " + fam[6:]) if fam.startswith("ветка ") else fam)
        return "%s · tier %s" % (fam, m.group(2))
    if " / " in s or _RX_PLUS.match(s):   # название теха: «Деревянная стена / Деревянная дверь +1»
        m = _RX_PLUS.match(s)
        body, tail = (m.group(1), m.group(2)) if m else (s, "")
        parts = [ex.get(p) for p in body.split(" / ")]
        if all(parts):
            return " / ".join(parts) + tail
    if s.startswith("ветка "):
        return "branch " + s[6:]
    return s


def _tr(obj, key=None):
    if isinstance(obj, str):
        return obj if key in _TR_SKIP else _tr_str(obj)
    if isinstance(obj, list):
        return [_tr(x, key) for x in obj]
    if isinstance(obj, dict):
        return {k: (v if k in _TR_SKIP else _tr(v, k)) for k, v in obj.items()}
    return obj


class PlayerWeb:
    def __init__(self, cfg, state, ct_events=None, ct_points=None, tt_log=None, web=None):
        self.cfg = cfg
        self.state = state
        self.web = web               # админ-панель (WebUI) — для входа стаффа и /admin/ на этом порту
        if web is not None:
            web.pweb = self          # админка берёт отсюда «имущество», журнал, историю, цены игрока
        self._view_links = {}        # одноразовые ссылки «глазами игрока» (GM): token -> {uid, nick, admin, exp}
        base = cfg.get("base_dir") or os.path.dirname(os.path.abspath(__file__))
        self._base = base
        self._ct_events = ct_events or os.path.join(base, "logs", "clan_events.jsonl")
        self._ct_points = ct_points or os.path.join(base, "logs", "clan_points.jsonl")
        self._tt_log = tt_log or os.path.join(base, "logs", "tech_track.jsonl")
        self._vt_log = os.path.join(base, "logs", "map_visits.jsonl")       # пишет webui._visit_track_loop
        self._vt_state = os.path.join(base, "visit_track_state.json")
        self._share_path = os.path.join(base, "planet_shares.json")     # кто какой планетой с кем поделился
        self._pchat_path = os.path.join(base, "logs", "planet_chat.jsonl")
        self._share_lock = threading.Lock()
        self._pchat_lock = threading.Lock()
        self._pchat = (None, {}, 0)  # (mtime/size, {map: [сообщение, ...]}, последний id)
        self._pchat_last = {}        # uid -> когда писал (не чаще PCHAT_EVERY с)
        self._sessions = {}          # tok -> {uid, nick, exp, fp?, chk?}
        self._slock = threading.Lock()
        self._remember_path = os.path.join(base, "playerweb_remember.json")
        # защита от перебора и журнал — общие с админкой (если она запущена)
        self.act = web.act if web else activity.ActivityLog(os.path.join(base, "logs", "activity.jsonl"))
        self.guard = web.guard if web else authguard.Guard(
            os.path.join(base, "auth_guard.json"), on_event=lambda r: self.act.write(dict(r, src="guard")))
        self._cache = {}
        self._market = {"data": None, "ts": 0, "running": False}
        self._map_img = {}           # map -> (ts, {w, h, pixels})
        self._map_lock = threading.Lock()
        self._map_busy = set()       # карты, которые сейчас перерисовываются в фоне
        self._map_seen = {}          # map -> когда её последний раз смотрели (что держать тёплым)
        self._file_mt = {}           # ("pix"|"containers", map) -> mtime map<N>.dt, с которого посчитан кэш
        self._prewarm_sets = (0, set(), set(), set())   # (когда, карты для картинок, карты с участками, системы)
        self._busy_t = {}            # ключ из _map_busy -> когда начали (ожидающим — сколько уже идёт)
        self._flock = threading.Lock()
        self._inflight = {}          # ключ _cached -> {ev, t0, d}: идущий расчёт, остальные его ждут
        self._tl = threading.local()     # .job — задача запроса, для которой считаем (ход для клиента)
        self._jobs = {}              # id -> задача долгого запроса игрока (см. _run_job)
        self._jlock = threading.Lock()
        self._tim = {}               # ключ этапа -> сколько секунд он обычно идёт (скользящее среднее)
        self._warm = {"run": False, "done": 0, "total": 0}     # проход прогрева: сколько карт осталось
        self._disk = os.path.join(base, "cache", "playerweb")
        self._disk_ready = threading.Event()
        self._disk_lock = threading.Lock()
        self._disk_maps = set()      # ("pix"|"cont", карта) — посчитано в прошлый запуск, лежит на диске, читаем по надобности
        self._dirty = False
        self._disk_saved = 0
        self._refresh_at = {}        # uid -> когда жал «Пересчитать»
        self._trade_own = {"terminals": [], "shops": []}   # с id владельцев — наружу только своё
        self._vehicles = None        # наземный/водный транспорт на картах (из того же фонового прохода)
        self._explored_path = os.path.join(base, "playerweb_explored.json")
        self._explored = players._read_json(self._explored_path) or {}   # "uid" -> {"map": [[bx, by], ...]}
        self._elock = threading.Lock()
        self._hist_path = os.path.join(base, "logs", "player_points.jsonl")
        self._price_path = os.path.join(base, "logs", "market_prices.jsonl")
        self._price_last = None      # время последнего снимка цен (читается из файла при первом снимке)
        self._sidx_path = os.path.join(base, "space_index.json")
        self._sidx = None            # (mtime файла, отсортированные диапазоны [(min, max, star)], stars)
        self._srv_sum = None         # {"t", "ru", "en"} — сводка сервера для главной и вкладки «Сервер»
        self._srv_lock = threading.Lock()
        self._stop = threading.Event()
        self._srv = None
        self._tls_srv = None         # HTTPS-сервер (playerweb.https), None = выключен/нет сертификата
        self._acme = None            # текущий выпуск: его challenges отдаём на /.well-known/acme-challenge/
        self._https = {"running": False, "last_error": None, "last_try": 0, "last_ok": 0}
        self._hlock = threading.Lock()

    # ---------------------------------------------------------------- lifecycle
    def _pcfg(self):
        return self.cfg.get("playerweb") or {}

    def start(self):
        host = self._pcfg().get("host", "0.0.0.0")
        port = int(self._pcfg().get("port", 80))
        self._srv = ThreadingHTTPServer((host, port), _Handler)
        self._srv.daemon_threads = True
        self._srv.webui = self      # _Handler зовёт server.webui.dispatch
        threading.Thread(target=self._srv.serve_forever, name="playerweb", daemon=True).start()
        # кэш прошлого запуска — с диска: игроки сразу видят данные, прогрев досчитывает изменившееся
        threading.Thread(target=self._disk_load, name="pw-disk", daemon=True).start()
        # рынок собирается минуты на больших мирах — прогреть заранее, чтобы первый игрок не ждал
        t = threading.Timer(60, self._market_first)
        t.daemon = True
        t.start()
        threading.Thread(target=self._bg_loop, name="pw-bg", daemon=True).start()
        threading.Thread(target=self._prewarm_loop, name="pw-prewarm", daemon=True).start()
        threading.Thread(target=self._space_index_loop, name="pw-space-index", daemon=True).start()
        logging.info("playerweb: панель игроков на http://%s:%d/", host, port)
        try:
            self.apply_https()
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: https")
        threading.Thread(target=self._https_loop, name="pw-https", daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            self._disk_save()
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: кэш на диск")
        self._tls_stop()
        try:
            if self._srv:
                self._srv.shutdown()
                self._srv.server_close()
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: ошибка остановки")

    # ------------------------------------------------------------------- HTTPS
    def _hcfg(self):
        return self._pcfg().get("https") or {}

    def _domain(self):
        return (self._hcfg().get("domain") or "").strip().lower().rstrip(".")

    def https_status(self):
        hc = self._hcfg()
        dom = self._domain()
        st = dict(self._https)
        st.update({"enabled": bool(hc.get("enabled")), "domain": dom, "builtin": bool(hc.get("builtin")),
                   "active": self._https_on(),
                   "port": int(hc.get("port", 443)),
                   "cert": acmecert.cert_info(self._base, dom) if dom else {"exists": False}})
        return st

    def apply_https(self):
        """Привести HTTPS к настройкам: выключить, поднять/перечитать сертификат или
        запустить выпуск. Зовётся при старте, после «Сохранить» в настройках и из
        цикла продления."""
        hc = self._hcfg()
        dom = self._domain()
        if not (hc.get("enabled") and dom and hc.get("builtin")):
            self._tls_stop()
            return
        info = acmecert.cert_info(self._base, dom)
        usable = info.get("exists") and not info.get("error") and info.get("days_left", 0) > 0 \
            and bool(info.get("staging")) == bool(hc.get("staging"))
        if usable:
            self._tls_start()
        else:
            self._tls_stop()
        if not usable or info.get("days_left", 0) < acmecert.RENEW_DAYS:
            # после неудачи не долбим Let's Encrypt (лимит 5 неудачных проверок в час)
            if time.time() - self._https["last_try"] > (3 * 3600 if self._https["last_error"] else 60):
                self.issue_cert()

    def issue_cert(self):
        """Выпуск/продление в фоне. False — уже идёт."""
        with self._hlock:
            if self._https["running"]:
                return False
            self._https.update(running=True, last_try=time.time())
        threading.Thread(target=self._issue_job, name="pw-acme", daemon=True).start()
        return True

    def _issue_job(self):
        hc = self._hcfg()
        dom = self._domain()
        try:
            self._acme = acmecert.Acme(self._base, hc.get("email") or "", staging=bool(hc.get("staging")))
            self._acme.issue(dom)
            self._https.update(last_error=None, last_ok=time.time())
            if self._hcfg().get("enabled") and self._domain() == dom:
                self._tls_start()
        except Exception as e:  # noqa: BLE001
            logging.exception("playerweb: сертификат для %s не получен", dom)
            self._https["last_error"] = str(e)
            bot = getattr(self.web, "bot", None)
            if bot is not None and hasattr(bot, "push_super"):
                try:
                    bot.push_super("🔒 HTTPS: сертификат для %s не получен — %s" % (dom, e))
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self._acme = None
            self._https["running"] = False

    def _tls_ctx(self):
        full, key = acmecert.cert_paths(self._base, self._domain())
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(full, key)
        ctx.set_alpn_protocols(["http/1.1"])
        return ctx

    def _tls_start(self):
        with self._hlock:
            ctx = self._tls_ctx()
            port = int(self._hcfg().get("port", 443))
            if self._tls_srv is not None and self._tls_srv.server_address[1] == port:
                self._tls_srv.ctx = ctx          # продление — новые соединения уже с новым сертификатом
                return
            self._tls_stop_locked()
            srv = _TLSServer((self._pcfg().get("host", "0.0.0.0"), port), _TLSHandler)
            srv.ctx = ctx
            srv.webui = self
            threading.Thread(target=srv.serve_forever, name="playerweb-https", daemon=True).start()
            self._tls_srv = srv
        logging.info("playerweb: HTTPS на порту %d, домен %s", port, self._domain())

    def _tls_stop(self):
        with self._hlock:
            self._tls_stop_locked()

    def _tls_stop_locked(self):
        srv, self._tls_srv = self._tls_srv, None
        if srv is None:
            return
        try:
            srv.shutdown()
            srv.server_close()
            logging.info("playerweb: HTTPS остановлен")
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: остановка HTTPS")

    def _https_loop(self):
        """Раз в 12 часов — не пора ли продлить (Let's Encrypt даёт 90 дней, продляем за 30)."""
        while not self._stop.wait(12 * 3600):
            try:
                self.apply_https()
            except Exception:  # noqa: BLE001
                logging.exception("playerweb: продление сертификата")

    def _https_on(self):
        """HTTPS реально работает: свой сервер с сертификатом или включён режим прокси."""
        hc = self._hcfg()
        if not (hc.get("enabled") and self._domain()):
            return False
        return self._tls_srv is not None if hc.get("builtin") else True

    def _https_gate(self, h):
        """Проверка ACME и редиректы на https://<домен>. True — запрос уже обработан."""
        if not getattr(h, "_tls", False) and not self._hcfg().get("builtin"):
            # TLS снят на обратном прокси: верим X-Forwarded-Proto только от доверенного
            tp = self._trusted()
            if tp and authguard._in_nets(h.client_address[0], tp) and \
                    (h.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https":
                h._tls = True
        path = h.path.split("?", 1)[0]
        if path.startswith("/.well-known/acme-challenge/"):
            h._nolog = True
            acme = self._acme
            ka = acme.challenges.get(path.rsplit("/", 1)[-1]) if acme else None
            if ka:
                logging.info("playerweb: проверка ACME с %s", h.client_address[0])
            self._send(h, 200 if ka else 404, "text/plain", ka or "not found")
            return True
        dom = self._domain()
        if not self._https_on():
            return False
        tls = getattr(h, "_tls", False)
        host = (h.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower().rstrip(".")
        if (tls and host == dom) or (not tls and not self._hcfg().get("redirect_http", True)):
            return False
        port = int(self._hcfg().get("port", 443)) if self._hcfg().get("builtin") else 443
        tail = h.path if h.path.startswith("/") else "/"
        h._nolog = True
        self._send(h, 301, "text/plain", "", {
            "Location": "https://%s%s%s" % (dom, "" if port == 443 else ":%d" % port, tail),
            "Cache-Control": "no-store"})
        return True

    # ------------------------------------------------------------ кэш на диске
    # После перезапуска панели всё посчитанное раньше берётся с диска: картинки карт и
    # сундуки — по файлу на карту (пишутся сразу после пересчёта), остальное (своё игроков,
    # рынок, разбор звёздных систем, отметки mtime и замеры времени) — одним state.bin.
    def _disk_path(self, name):
        return os.path.join(self._disk, name)

    # Формат: {"head": zlib(pickle(obj без большого списка)), "key": имя списка в obj["d"], "parts": [zlib(pickle(кусок))]}.
    # Один pickle на десятки МБ объектов держит GIL секунды — вся панель стоит; кусками — между ними отвечают запросы.
    @staticmethod
    def _dumps(o):
        return zlib.compress(pickle.dumps(o, pickle.HIGHEST_PROTOCOL), 1)

    def _disk_write(self, name, obj, key=None):
        parts = []
        if key and isinstance((obj.get("d") or {}).get(key), list):
            lst = obj["d"][key]
            obj = dict(obj, d={k: v for k, v in obj["d"].items() if k != key})
            for i in range(0, len(lst), DISK_CHUNK):
                parts.append(self._dumps(lst[i:i + DISK_CHUNK]))
                time.sleep(0)
        else:
            key = None
        blob = pickle.dumps({"head": self._dumps(obj), "key": key, "parts": parts}, pickle.HIGHEST_PROTOCOL)
        os.makedirs(self._disk, exist_ok=True)
        tmp = self._disk_path(name + ".tmp")
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, self._disk_path(name))

    def _disk_read(self, name):
        with open(self._disk_path(name), "rb") as f:
            outer = pickle.loads(f.read())
        obj = pickle.loads(zlib.decompress(outer["head"]))
        if not isinstance(obj, dict) or obj.get("v") != DISK_VER:
            return None
        if outer.get("key"):
            lst = []
            gc_on = gc.isenabled()
            gc.disable()        # сотни тысяч новых объектов — сборщик мусора иначе стопорит все потоки на сотни мс
            try:
                for p in outer["parts"]:
                    lst.extend(pickle.loads(zlib.decompress(p)))
                    time.sleep(0)
            finally:
                if gc_on:
                    gc.enable()
            obj["d"][outer["key"]] = lst
        return obj

    def _disk_map_save(self, kind, mp, mt, ts, d):
        self._disk_maps.discard((kind, mp))
        self._dirty = True          # новый mtime карты — в state.bin
        try:
            self._disk_write("%s_%d.bin" % (kind, mp), {"v": DISK_VER, "mt": mt, "ts": ts, "d": d},
                             key="containers" if kind == "cont" else None)
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: кэш карты %s на диск", mp)

    def _disk_map_get(self, kind, mp):
        """Карта из кэша прошлого запуска — в память (только когда она понадобилась)."""
        if (kind, mp) not in self._disk_maps:
            return False
        self._disk_maps.discard((kind, mp))
        nm = self._mname(mp)
        what = ("карта «%s»" % nm, "map «%s»" % nm) if kind == "pix" else ("сундуки карты «%s»" % nm, "chests of map «%s»" % nm)
        try:
            x = self._timed("disk:%s:%d" % (kind, mp), "Читаю сохранённое: " + what[0], "Reading saved data: " + what[1],
                            lambda: self._disk_read("%s_%d.bin" % (kind, mp)))
        except Exception:  # noqa: BLE001
            logging.warning("playerweb: кэш %s_%d не читается — пропущен", kind, mp)
            return False
        if not x:
            return False
        if kind == "pix":
            self._map_img.setdefault(mp, (x["ts"], x["d"]))
            self._file_mt[("pix", mp)] = x["mt"]
        else:
            self._cache.setdefault(("containers", mp), (x["ts"], x["d"]))
            self._file_mt[("containers", mp)] = x["mt"]
        return True

    def _have(self, kind, mp):
        """Карта уже посчитана — в памяти или на диске с прошлого запуска."""
        return (mp in self._map_img if kind == "pix" else ("containers", mp) in self._cache) or (kind, mp) in self._disk_maps

    def _disk_save(self):
        """Всё, кроме карт (их пишет сам пересчёт), — если что-то менялось."""
        if not self._dirty or not self._disk_ready.is_set():
            return
        with self._disk_lock:
            self._disk_save_locked()

    def _disk_save_locked(self):
        self._dirty = False
        m = self._market
        st = {"v": DISK_VER, "t": time.time(),
              "cache": {k: v for k, v in list(self._cache.items()) if not (isinstance(k, tuple) and k[0] == "containers")},
              "file_mt": dict(self._file_mt), "tim": dict(self._tim),
              "market": {"data": m["data"], "ts": m["ts"], "sig": m.get("sig"), "own": self._trade_own,
                         "vehicles": self._vehicles} if m["data"] else None,
              "star": dict(players._STAROBJ_CACHE)}
        t0 = time.time()
        self._disk_write("state.bin", st)
        if time.time() - t0 > 3:
            logging.info("playerweb: кэш на диск %.1f с", time.time() - t0)

    def _disk_load(self):
        t0 = time.time()
        n = 0
        try:
            try:
                st = self._disk_read("state.bin")
            except FileNotFoundError:
                st = None
            except Exception:  # noqa: BLE001
                logging.warning("playerweb: кэш state.bin не читается — начинаем с нуля")
                st = None
            if st:
                for k, v in st["cache"].items():
                    if isinstance(k, tuple) and k[0] == "where":
                        # Ранние записи не сохраняли id карты для сундуков.
                        if any(p["kind"] in ("chest", "ground") and "map" not in p
                               for p in v[1].get("places", ())):
                            continue
                    self._cache.setdefault(k, v)
                for k, v in st["file_mt"].items():
                    self._file_mt.setdefault(k, v)
                for k, v in st["tim"].items():
                    self._tim.setdefault(k, v)
                m = st.get("market")
                if m and not self._market["data"]:
                    self._market.update(data=m["data"], ts=m["ts"], sig=m["sig"])
                    self._trade_own = m["own"]
                    self._vehicles = m["vehicles"]
                for k, v in (st.get("star") or {}).items():
                    players._STAROBJ_CACHE.setdefault(k, v)
            names = os.listdir(self._disk) if os.path.isdir(self._disk) else []
            for fn in names:        # сами карты — по надобности (_disk_map_get): читать все сразу — десятки секунд
                kind, _, rest = fn.partition("_")
                if kind in ("pix", "cont") and rest.endswith(".bin") and rest[:-4].isdigit():
                    self._disk_maps.add((kind, int(rest[:-4])))
                    n += 1
            if st or n:
                logging.info("playerweb: кэш с диска — файлов карт %d, записей %d, %.1f с",
                             n, len((st or {}).get("cache") or {}), time.time() - t0)
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: кэш с диска")
        finally:
            self._disk_ready.set()

    def _market_first(self):
        """Первый рынок после запуска: с диска уже есть — пересобираем только если игра что-то изменила."""
        self._disk_ready.wait(120)
        m = self._market
        if m["running"]:
            return
        wd = players.find_world_dir(self.cfg)
        if m["data"] and wd and self._market_sig(wd) == m.get("sig"):
            return
        m["running"] = True
        self._market_build()

    # ------------------------------------------------------------ ход долгих расчётов
    # Запрос игрока считается в своей задаче: уложился в JOB_WAIT — ответ как обычно, нет —
    # клиенту уходит номер задачи, а он раз в секунду спрашивает /api/job: этап, сколько
    # прошло и сколько примерно осталось (по замерам прошлых расчётов, _tim).
    def _tput(self, key, dt):
        old = self._tim.get(key)
        self._tim[key] = round(dt if old is None else old * 0.6 + dt * 0.4, 2)
        self._dirty = True

    def _stage(self, ru, en=None, eta=None, since=None):
        """Что сейчас считается для запроса игрока. Вне запроса (фон) — ничего."""
        j = getattr(self._tl, "job", None)
        if j is not None:
            j.update(stage={"ru": ru, "en": en or ru}, st_eta=eta, st_t0=since or time.time())

    def _count(self, done, total):
        j = getattr(self._tl, "job", None)
        if j is not None:
            j.update(done=done, total=total)

    def _timed(self, tkey, ru, en, fn):
        """Этап с замером: сколько он обычно идёт — в оценку «осталось» (быстрые, из кэша, не считаем)."""
        self._stage(ru, en, eta=self._tim.get(tkey))
        t0 = time.time()
        d = fn()
        dt = time.time() - t0
        if dt >= 0.3 and (not isinstance(d, dict) or d.get("ok", True)):
            self._tput(tkey, dt)
        return d

    def _mname(self, mp):
        return "Космос" if mp == 0 else self._map_names().get(mp) or "карта %s" % mp

    def _busy_wait(self, key, tkey, ru, en, limit):
        """Эту карту уже считает другой поток — ждём его (до limit с), показывая ход."""
        self._stage(ru, en, eta=self._tim.get(tkey), since=self._busy_t.get(key))
        end = time.time() + limit
        while key in self._map_busy and time.time() < end:
            time.sleep(0.2)

    def _flight(self, key, fn, label=None):
        """Один расчёт на ключ: кто пришёл, пока он идёт, — ждёт его результата, а не считает сам."""
        with self._flock:
            f = self._inflight.get(key)
            mine = f is None
            if mine:
                f = self._inflight[key] = {"ev": threading.Event(), "t0": time.time(), "d": None}
        tkey = "c:%s" % (key[0] if isinstance(key, tuple) else key)
        ru, en = label or ("Расчёт", "Calculating")
        if not mine:        # ждём чужой расчёт — показываем его этапы
            self._stage(ru, en, eta=self._tim.get(tkey), since=f["t0"])
            j, end = getattr(self._tl, "job", None), time.time() + 900
            while not f["ev"].wait(0.5) and time.time() < end:
                src = f.get("j")
                if j is not None and src is not None and src.get("stage"):
                    j.update({k: src.get(k) for k in ("stage", "st_t0", "st_eta", "done", "total")})
            return f["d"] or {"ok": False, "error": "расчёт не завершился"}
        shadow = getattr(self._tl, "job", None) is None
        if shadow:          # считаем не для запроса (фон, вход) — этапы всё равно пишем, их увидят ждущие
            self._tl.job = {"stage": None, "st_t0": time.time(), "st_eta": None, "done": None, "total": None}
        f["j"] = self._tl.job
        try:
            self._stage(ru, en, eta=self._tim.get(tkey))
            t0 = time.time()
            d = fn()
            if d.get("ok"):
                self._cache[key] = (time.time(), d)
                self._dirty = True
                if time.time() - t0 >= 0.3:
                    self._tput(tkey, time.time() - t0)
            f["d"] = d
            return d
        finally:
            if shadow:
                self._tl.job = None
            with self._flock:
                self._inflight.pop(key, None)
            f["ev"].set()

    def _flight_bg(self, key, fn, label=None):
        if key not in self._inflight:
            threading.Thread(target=self._flight, args=(key, fn, label), name="pw-swr", daemon=True).start()

    def _run_job(self, uid, key, route, fn):
        now = time.time()
        with self._jlock:
            for k, x in list(self._jobs.items()):      # клиент не забрал результат — выбросить
                if x["end"] and now - x["end"] > JOB_KEEP:
                    self._jobs.pop(k, None)
            j = next((x for x in self._jobs.values() if x["uid"] == uid and x["key"] == key
                      and (not x["end"] or now - x["end"] < 30)), None)
            if j is None:       # тот же запрос, пока он считается, — к той же задаче
                j = {"id": secrets.token_urlsafe(9), "uid": uid, "key": key, "route": route, "t0": now, "end": 0,
                     "stage": None, "st_t0": now, "st_eta": None, "done": None, "total": None,
                     "eta": self._tim.get("r:%s:%s" % (route, uid)) or self._tim.get("r:" + route),
                     "d": None, "ev": threading.Event()}
                self._jobs[j["id"]] = j
                threading.Thread(target=self._job_run, args=(j, fn), name="pw-job", daemon=True).start()
        j["ev"].wait(JOB_WAIT)
        return self._job_take(j)

    def _job_take(self, j):
        """Готово — результат (задача забыта), иначе — ход расчёта."""
        if j["ev"].is_set():
            with self._jlock:
                self._jobs.pop(j["id"], None)
            result = j["d"]
            key = {"my-chests": "maps", "where": "places"}.get(j["route"])
            rows = result.get(key, ()) if key and result else ()
            if any(row.get("station") for row in rows):
                # Игрок мог покинуть клан, пока фоновая задача читала карту.
                wd = players.find_world_dir(self.cfg)
                stations = self._my_station_maps(wd, j["uid"]) if wd else {}
                allowed = [r for r in rows if not r.get("station") or r["map"] in stations]
                if len(allowed) != len(rows):
                    result = dict(result, **{key: allowed})
                    if key == "places":
                        result["total"] = self._where_totals(allowed)
            return result
        now = time.time()
        el = now - j["t0"]
        left = j["eta"] - el if j["eta"] else None
        if j["st_eta"]:
            sl = j["st_eta"] - (now - j["st_t0"])
            left = sl if left is None or left < sl else left
        w = self._warm
        return {"ok": True, "job": j["id"], "stage": j["stage"], "elapsed": round(el, 1),
                "left": round(left, 1) if left is not None else None, "done": j["done"], "total": j["total"],
                "warm": {"done": w["done"], "total": w["total"]} if w["run"] and w["total"] > 1 else None}

    def _job_run(self, j, fn):
        self._tl.job, self._tl.stale = j, 0
        try:
            d = fn()
            if isinstance(d, dict) and self._tl.stale:
                d = dict(d, _stale=int(self._tl.stale))
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: %s", j["key"])
            d = {"ok": False, "error": "internal"}
        finally:
            self._tl.job = None
        dt = time.time() - j["t0"]
        if dt >= JOB_WAIT and isinstance(d, dict) and d.get("ok"):
            self._tput("r:%s:%s" % (j["route"], j["uid"]), dt)
            self._tput("r:" + j["route"], dt)
        j["d"], j["end"] = d, time.time()
        j["ev"].set()

    def _api_job_poll(self, uid, q):
        jid = (q.get("id") or [""])[0]
        with self._jlock:
            j = self._jobs.get(jid)
        if not j or j["uid"] != uid:
            return {"error": "job_gone"}
        j["ev"].wait(0.8)
        return self._job_take(j)

    # ------------------------------------------------------------ фоновый цикл
    def _bg_loop(self):
        """Раз в SAMPLE_SEC: блоки 8×8, где стоят онлайн-игроки (туман войны
        запоминает исследованное), сводка «Сервер»; раз в час — снимок
        уровня/рейтинга/техов для «Моей истории». Карты греет _prewarm_loop."""
        if self._stop.wait(30):
            return
        last_hist = 0
        for ln in players._read_text(self._hist_path, tail_bytes=200_000).splitlines()[-1:]:
            try:
                last_hist = json.loads(ln).get("t", 0)
            except ValueError:
                pass
        while not self._stop.is_set():
            try:
                wd = players.find_world_dir(self.cfg)
                if wd:
                    self._sample_explored(wd)
                    if time.time() - last_hist >= HISTORY_SEC:
                        self._history_snapshot(wd)
                        last_hist = time.time()
            except Exception:  # noqa: BLE001
                logging.exception("playerweb: фоновый цикл")
            if time.time() - (self._srv_sum or {}).get("t", 0) >= SERVER_SUMMARY_SEC - 60:
                try:
                    self._server_refresh()
                except Exception:  # noqa: BLE001
                    logging.exception("playerweb: сводка сервера")
            # карты и сундуки держит тёплыми pw-prewarm (_prewarm_loop) — для всех карт игроков
            if self._stop.wait(SAMPLE_SEC):
                return

    # ------------------------------------------------------------ прогрев
    def _map_file_mt(self, wd, mp):
        try:
            return os.path.getmtime(os.path.join(wd, "Data", "maps", "map%d.dt" % mp))
        except OSError:
            return None

    def _stale(self, kind, wd, mp):
        """Кэш карты устарел = игра пересохранила map<N>.dt после того, как мы его посчитали."""
        return self._file_mt.get((kind, mp)) != self._map_file_mt(wd, mp)

    def _panel_uids(self):
        """Кто пользуется панелью: открытые сессии + «Запомнить меня» (не истёкшие)."""
        with self._slock:
            uids = {v["uid"] for v in self._sessions.values()}
        now = time.time()
        uids |= {v.get("uid") for v in self._remember_load().values()
                 if isinstance(v, dict) and v.get("exp", 0) > now and v.get("uid") is not None}
        return uids

    def _prewarm_targets(self, wd):
        """(карты для картинок, карты с участками, звёздные системы с участками) по ВСЕМ игрокам —
        пересобирается раз в PREWARM_SETS_SEC (чтение всех user*.json)."""
        t, pix, terr, stars = self._prewarm_sets
        if time.time() - t < PREWARM_SETS_SEC and pix:
            return pix, terr, stars
        pix, terr = set(), set()
        for u in players.load_user_list(wd):
            raw = players._read_json(players._user_file(wd, u)) or {}
            mine = {tt.get("mapId") for tt in raw.get("userTerritories") or [] if tt.get("mapId")}
            terr |= mine
            pix |= mine
            if raw.get("mapId"):
                pix.add(raw["mapId"])
        with self._elock:
            pix |= {int(k) for v in self._explored.values() for k, pts in (v or {}).items() if pts}
        pix.discard(0)
        stars = {st for st in (self._star_of(mp) for mp in terr) if st is not None}
        self._prewarm_sets = (time.time(), pix, terr, stars)
        return pix, terr, stars

    def _prewarm_once(self, wd, personal=False):
        """Один проход: всё, что устарело по файлам, — пересчитать. Большие карты — десятки
        секунд, поэтому по одной, с паузой (процесс панели в пониженном приоритете)."""
        pix, terr, stars = self._prewarm_targets(wd)
        first = lambda m: m not in self._map_seen       # сначала то, что смотрят
        todo = [("containers", mp) for mp in sorted(terr, key=first)
                if not self._have("cont", mp) or self._stale("containers", wd, mp)] + \
               [("pix", mp) for mp in sorted(pix, key=first) if not self._have("pix", mp) or self._stale("pix", wd, mp)]
        self._warm = {"run": True, "done": 0, "total": len(todo)}
        try:
            for kind, mp in todo:
                if self._stop.is_set():
                    return
                if kind == "containers":
                    self._containers_refresh(wd, mp)
                else:
                    self._map_refresh(mp)
                self._warm["done"] += 1
                self._stop.wait(0.2)
        finally:
            self._warm["run"] = False
        for st in sorted(stars):            # «Космос»: разбор большой системы — до десятков секунд
            if self._stop.is_set():
                return
            self._star_objects(st)          # сам кэширует по mtime star<N>.json
        m = self._market
        if time.time() - m["ts"] > MARKET_CACHE_SEC and not m["running"]:
            sig = self._market_sig(wd)
            if sig != m.get("sig"):
                m["running"] = True
                self._market_build()
        if personal:
            for u in sorted(self._panel_uids()):
                if self._stop.is_set():
                    return
                self._personal_refresh(u)

    def _market_sig(self, wd):
        """Подпись входов рынка: терминалы + файлы карт (магазины и транспорт — в map*.dt)."""
        try:
            md = os.path.join(wd, "Data", "maps")
            mts = max((e.stat().st_mtime for e in os.scandir(md) if e.name.endswith(".dt")), default=0)
        except OSError:
            mts = 0
        try:
            tm = os.path.getmtime(os.path.join(wd, "Data", "game", "terminals.dt2"))
        except OSError:
            tm = 0
        return (mts, tm)

    def _prewarm_loop(self):
        """Держит общие данные панели тёплыми для всех карт игроков: картинки карт, сундуки,
        системы космоса, рынок — только когда игра их пересохранила; раз в PERSONAL_SEC —
        карточка и «Где лежит» тех, кто заходил в панель. Первый проход — несколько минут."""
        if self._stop.wait(15):
            return
        self._disk_ready.wait(300)
        self._disk_saved = time.time()
        last_personal = 0
        while not self._stop.is_set():
            t0 = time.time()
            try:
                wd = players.find_world_dir(self.cfg)
                if wd:
                    personal = time.time() - last_personal >= PERSONAL_SEC
                    self._prewarm_once(wd, personal)
                    if personal:
                        last_personal = time.time()
                if time.time() - self._disk_saved >= DISK_SAVE_SEC:
                    self._disk_saved = time.time()
                    self._disk_save()
            except Exception:  # noqa: BLE001
                logging.exception("playerweb: прогрев")
            dt = time.time() - t0
            if dt > 30:
                logging.info("playerweb: прогрев %.0f с", dt)
            if self._stop.wait(PREWARM_SEC):
                return

    # ------------------------------------------------------------ своё: карточка и «Где лежит»
    _L_DETAIL = ("Профиль персонажа", "Character profile")
    _L_WHERE = ("Где лежит: собираю всё имущество", "Where is it: collecting all belongings")

    def _detail(self, uid):
        return self._cached(("detail", uid), PERSONAL_TTL, lambda: players.player_detail(self.cfg, uid),
                            swr=PERSONAL_SWR, label=self._L_DETAIL, mark=True)

    def _where(self, uid):
        return self._cached(("where", uid), PERSONAL_TTL, lambda: self._where_all(uid),
                            swr=PERSONAL_SWR, label=self._L_WHERE, mark=True)

    def _personal_refresh(self, uid):
        """Пересчитать своё (карточка, «Где лежит») и положить в кэш; пока считается,
        запросы получают прежнее (или ждут этот же расчёт)."""
        self._flight(("detail", uid), lambda: players.player_detail(self.cfg, uid), self._L_DETAIL)
        self._flight(("where", uid), lambda: self._where_all(uid), self._L_WHERE)

    def _personal_warm(self, uid):
        """Сразу после входа: своё — в кэш, пока игрок выбирает вкладку."""
        try:
            self._detail(uid)
            self._where(uid)
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: прогрев после входа")

    def _api_refresh(self, h, s):
        """Кнопка «Пересчитать»: своё — сразу; общие карты игрока, если игра их пересохранила, —
        в фоне; рынок — в фоне, если старше минуты. Не чаще REFRESH_EVERY с на игрока."""
        uid = s["uid"]
        now = time.time()
        wait = REFRESH_EVERY - (now - self._refresh_at.get(uid, 0))
        if wait > 0:
            return self._json(h, {"error": "throttled", "retry": int(wait) + 1}, 429)
        self._refresh_at[uid] = now
        wd, raw, ids = self._my_map_ids(uid)
        if not wd:
            return self._json(h, {"ok": False, "error": "каталог мира не найден"}, 404)
        self._personal_refresh(uid)
        terr = {t.get("mapId") for t in raw.get("userTerritories") or [] if t.get("mapId")}
        terr.update(self._my_station_maps(wd, uid, raw))
        todo = [("containers", mp) for mp in sorted(terr) if self._stale("containers", wd, mp)] + \
               [("pix", mp) for mp in ids if self._stale("pix", wd, mp)]

        def bg():
            for kind, mp in todo:
                if kind == "containers":
                    self._containers_refresh(wd, mp)
                else:
                    self._map_refresh(mp)
            self._flight(("where", uid), lambda: self._where_all(uid), self._L_WHERE)    # сундуки могли обновиться
        if todo:
            threading.Thread(target=bg, name="pw-refresh", daemon=True).start()
        m = self._market
        if now - m["ts"] > 60 and not m["running"]:
            m["running"] = True
            threading.Thread(target=self._market_build, name="pw-market", daemon=True).start()
        self._event(h, "refresh", s["nick"], uid=uid, sid=h._sid, d="карт в фоне: %d" % len(todo))
        return self._json(h, {"ok": True, "pending_maps": len(todo)})

    def _sample_explored(self, wd):
        """-> карты онлайн-игроков, у которых открыта панель (их стоит держать
        тёплыми: перерисовка карты — десятки секунд, всё подряд греть накладно)."""
        maps, changed = set(), False
        with self._slock:
            panel_uids = {v["uid"] for v in self._sessions.values()}
        for u, on in players._online_now(wd).items():
            if not on:
                continue
            raw = players._read_json(players._user_file(wd, u)) or {}
            pos = self._my_pos(wd, raw)
            if pos.get("map") in (None, 0) or pos.get("x") is None:
                continue
            if u in panel_uids:
                maps.add(pos["map"])
                maps.update(t.get("mapId") for t in raw.get("userTerritories") or [] if t.get("mapId"))
            b = [int(pos["x"]) // 8, int(pos["y"]) // 8]
            with self._elock:
                lst = self._explored.setdefault(str(u), {}).setdefault(str(pos["map"]), [])
                if b not in lst:
                    lst.append(b)
                    changed = True
        if changed:
            with self._elock:
                tmp = self._explored_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._explored, f, separators=(",", ":"))
                os.replace(tmp, self._explored_path)
        return maps

    def _history_snapshot(self, wd):
        tcost = players._load_ref(wd, "tech.json", "id", "cost")
        row = {}
        for u in players.load_user_list(wd):
            raw = players._read_json(players._user_file(wd, u)) or {}
            if not raw:
                continue
            techs = raw.get("techList") or []
            row[str(u)] = [raw.get("unitLevel"), raw.get("addRating"), len(techs),
                           round(float(raw.get("timeGame") or 0) / 3600.0, 1),
                           round(sum(tcost.get(t) or 0 for t in techs) / 60.0, 1)]
        os.makedirs(os.path.dirname(self._hist_path), exist_ok=True)
        with open(self._hist_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": int(time.time()), "u": row}, separators=(",", ":")) + "\n")
        logging.info("playerweb: снимок истории (%d игроков)", len(row))
        self._history_compact()

    def _history_compact(self, full_days=30):
        """Раз в сутки: старше ``full_days`` дней оставить один снимок в день
        (почасовые нужны только для свежего; иначе ~0,3 МБ/сутки на 370 игроков)."""
        if time.time() - getattr(self, "_hist_compacted", 0) < 86400:
            return
        self._hist_compacted = time.time()
        cut = time.time() - full_days * 86400
        keep, days, dropped = [], set(), 0
        for ln in players._read_text(self._hist_path).splitlines():
            try:
                t = json.loads(ln).get("t", 0)
            except ValueError:
                continue
            if t < cut:
                day = time.strftime("%Y-%m-%d", time.localtime(t))
                if day in days:
                    dropped += 1
                    continue
                days.add(day)
            keep.append(ln)
        if dropped:
            tmp = self._hist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(keep) + "\n")
            os.replace(tmp, self._hist_path)
            logging.info("playerweb: история прорежена — убрано %d старых почасовых снимков", dropped)

    # ------------------------------------------------------------------ helpers
    def _send(self, h, status, ctype, body, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        h._st = status
        try:
            h.send_response(status)
            h.send_header("Content-Type", ctype)
            h.send_header("Content-Length", str(len(body)))
            h.send_header("X-Content-Type-Options", "nosniff")
            h.send_header("Referrer-Policy", "no-referrer")
            h.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                if k == "Set-Cookie" and getattr(h, "_tls", False) and "Secure" not in v:
                    v += "; Secure"      # по HTTPS куки не должны уходить по http
                h.send_header(k, v)
            h.end_headers()
            if h.command != "HEAD":
                h.wfile.write(body)
        except ConnectionError:  # разрыв, сброс, обрыв (WinError 10053) — клиент ушёл
            pass

    def _json(self, h, obj, status=200, set_cookie=None):
        extra = {"Cache-Control": "no-store"}
        if set_cookie:
            extra["Set-Cookie"] = set_cookie
        return self._send(h, status, "application/json; charset=utf-8",
                          json.dumps(obj, ensure_ascii=False, default=str), extra)

    def _body(self, h):
        try:
            n = min(int(h.headers.get("Content-Length") or 0), 65536)
        except ValueError:
            n = 0
        try:
            v = json.loads(h.rfile.read(n).decode("utf-8")) if n > 0 else {}
            v = v if isinstance(v, dict) else {}
        except Exception:  # noqa: BLE001
            v = {}
        h._req_body = v
        return v

    @staticmethod
    def _thash(tok):
        return hashlib.sha256(tok.encode("utf-8")).hexdigest()

    def _code_fp(self, uid):
        """Отпечаток текущего игрового пароля: сменил пароль — запомненные входы гаснут."""
        code = players.player_code(self.cfg, uid) or ""
        return hashlib.sha256(("%s:%s" % (uid, code)).encode("utf-8")).hexdigest()[:24] if code else ""

    def _remember_load(self):
        d = players._read_json(self._remember_path) or {}
        return d if isinstance(d, dict) else {}

    def _remember_save(self, d):
        now = time.time()
        d = {k: v for k, v in d.items() if (v or {}).get("exp", 0) > now}
        tmp = self._remember_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, self._remember_path)

    def _session(self, h):
        c = http.cookies.SimpleCookie(h.headers.get("Cookie", ""))
        if "pview" in c:        # «глазами игрока» (GM) — поверх своей сессии, пока не выйти из просмотра
            with self._slock:
                s = self._sessions.get(c["pview"].value)
                if s and s.get("imp") and s["exp"] > time.time():
                    h._who, h._uid, h._sid = "%s [GM %s]" % (s["nick"], s["imp"]), s["uid"], self._thash(c["pview"].value)[:10]
                    return c["pview"].value, s
        tok = c["psid"].value if "psid" in c else ""
        if not tok:
            return "", None
        now = time.time()
        with self._slock:
            s = self._sessions.get(tok)
            if not s:   # после перезапуска панели — поднять из «запомненных»
                r = self._remember_load().get(self._thash(tok))
                if r and r.get("exp", 0) > now:
                    s = {"uid": r["uid"], "nick": r["nick"], "exp": r["exp"], "fp": r.get("fp"), "chk": 0}
                    self._sessions[tok] = s
            if s and s["exp"] < now:
                self._sessions.pop(tok, None)
                s = None
            if s and s.get("fp") and now - s.get("chk", 0) > REMEMBER_RECHECK:
                if self._code_fp(s["uid"]) != s["fp"]:
                    self._sessions.pop(tok, None)
                    d = self._remember_load()
                    d.pop(self._thash(tok), None)
                    self._remember_save(d)
                    logging.info("playerweb: запомненный вход %s сброшен — пароль сменён", s["nick"])
                    return tok, None
                s["chk"] = now
        if s:
            h._who, h._uid, h._sid = s["nick"], s["uid"], self._thash(tok)[:10]
        return tok, s

    def _title(self):
        return (self._pcfg().get("title") or "").strip() or \
            ((self.cfg.get("webui") or {}).get("title") or "").strip() or "Sigma World"

    def _cached(self, key, ttl, fn, swr=0, label=None, mark=False):
        """Кэш: свежее — сразу; моложе ttl+swr — тоже сразу, а пересчёт в фоне (mark — пометить
        ответ «данные N с назад, обновляются»); иначе считаем (один расчёт на ключ, см. _flight)."""
        hit = self._cache.get(key)
        age = time.time() - hit[0] if hit else None
        if hit and age < ttl:
            return hit[1]
        if hit and age < ttl + swr:
            self._flight_bg(key, fn, label)
            if mark:
                self._tl.stale = max(getattr(self._tl, "stale", 0) or 0, age)
            return hit[1]
        return self._flight(key, fn, label)

    # ---------------------------------------------------------------- dispatch
    def _trusted(self):
        raw = tuple(self._pcfg().get("trusted_proxies") or [])
        if getattr(self, "_tp_key", None) != raw:
            self._tp, self._tp_key = authguard.parse_nets(raw), raw
        return self._tp

    def dispatch(self, h, method):
        """Обработка запроса + строка в журнал активности (для GM)."""
        t0 = time.time()
        h.real_ip = authguard.client_ip(h, self._trusted())
        if self._https_gate(h):
            return
        try:
            return self._dispatch(h, method)
        finally:
            mt = getattr(self.web, "metrics", None)
            if mt is not None and not getattr(h, "_via", None):     # /admin/… считает сама админка
                mt.http("player", (time.time() - t0) * 1000)
            try:
                self._log_request(h, method, t0)
            except Exception:  # noqa: BLE001
                logging.exception("playerweb: журнал активности")

    def _log_request(self, h, method, t0):
        path, _, qs = h.path.partition("?")
        if getattr(h, "_nolog", False) or getattr(h, "_via", None) or path == "/favicon.ico":
            return          # /admin/… пишет сама админка
        st = getattr(h, "_st", None)
        if path.startswith("/api/"):
            ev = "denied" if st in (401, 403, 429) and path != "/api/session" else "req"
        elif path in ("/", "/index.html"):
            ev = "page"
        else:
            ev = "probe"
        ip = _cip(h)
        sid = getattr(h, "_sid", None)
        rep = 0
        if method == "GET" and ev in ("req", "page"):
            rep = self.act.dedup(("p", sid or ip, h.path))
            if rep is True:
                return
        q = {k: (v[0] if len(v) == 1 else v) for k, v in urllib.parse.parse_qs(qs).items()}
        rec = {"src": "player", "ev": ev, "user": getattr(h, "_who", None), "uid": getattr(h, "_uid", None),
               "ip": ip, "sid": sid, "m": method, "path": path, "q": activity.redact(q) if q else None,
               "st": st, "ms": int((time.time() - t0) * 1000), "rep": rep or None}
        if method == "POST":
            rec["body"] = activity.redact(getattr(h, "_req_body", None))
        if ev in ("page", "probe") or (ev == "denied" and not sid):
            rec["ua"] = (h.headers.get("User-Agent") or "")[:200]
        self.act.write(rec)

    def _event(self, h, ev, nick, **kw):
        h._nolog = True
        rec = {"src": "player", "ev": ev, "user": (nick or "")[:64], "ip": _cip(h),
               "ua": (h.headers.get("User-Agent") or "")[:200]}
        rec.update(kw)
        self.act.write(rec)

    def _dispatch(self, h, method):
        ip = _cip(h)
        raw_nets = tuple(self._pcfg().get("allowed_nets") or [])
        if raw_nets:
            try:
                nets = _parse_nets(raw_nets)
            except ValueError:
                nets = []
            if not _ip_allowed(ip, nets):
                return self._send(h, 403, "text/plain; charset=utf-8", "403")
        try:
            path, _, qs = h.path.partition("?")
            q = urllib.parse.parse_qs(qs)
            if path in ("/", "/index.html") and method == "GET":
                try:        # версия иконки в адресе: сменили в админке — браузер не держит старую
                    favv = int(os.path.getmtime(os.path.join(self._base, "favicon.img")))
                except OSError:
                    favv = 0
                return self._send(h, 200, "text/html; charset=utf-8",
                                  PAGE.replace("__TITLE__", html.escape(self._title())).replace("__FAVV__", str(favv))
                                  .replace("__APPID__", str(int(self.cfg.get("game_appid") or 0))),
                                  {"Cache-Control": "no-store"})
            if path == "/admin" or path.startswith("/admin/"):
                if not (self.web and self._pcfg().get("admin_proxy")):
                    return self._send(h, 404, "text/plain; charset=utf-8", "not found")
                # только тем, кто уже вошёл в админку (кнопка «Админка» у стаффа) и сохранил роль;
                # остальным — 403 без формы входа: подбирать пароль здесь не через что
                if not self.web.session_ok(h):
                    return self._send(h, 403, "text/html; charset=utf-8",
                                      '<!doctype html><meta charset="utf-8"><title>403</title>'
                                      '<p style="font:16px system-ui;margin:40px">403 — админка открывается только '
                                      'через кнопку «Админка» в <a href="/">панели игрока</a> '
                                      '(для игроков с ролью в игре).</p>')
                if path == "/admin":
                    return self._send(h, 302, "text/plain", "", {"Location": "/admin/"})
                h.path = h.path[len("/admin"):]
                return self.web.dispatch(h, method, prefix="/admin")
            if path == "/view-as" and method == "GET":
                return self._view_as(h, q)
            if path == "/favicon.ico":
                p = os.path.join(self._base, "favicon.img")
                if os.path.exists(p):
                    with open(p, "rb") as f:
                        data = f.read()
                    return self._send(h, 200, "image/png" if data[:4] == b"\x89PNG" else "image/x-icon",
                                      data, {"Cache-Control": "max-age=3600"})
                return self._send(h, 404, "text/plain", b"")
            if not path.startswith("/api/"):
                return self._send(h, 404, "text/plain; charset=utf-8", "not found")
            route = path[5:].strip("/")
            # POST — только с нашим заголовком: кросс-сайтовая форма его не пошлёт
            if method == "POST" and h.headers.get("X-Requested-With") != "swp":
                return self._json(h, {"error": "csrf"}, 403)
            if route == "session" and method == "GET":
                tok, s = self._session(h)
                return self._json(h, {"authed": bool(s), "nick": s["nick"] if s else "", "title": self._title(),
                                      "staff": self._staff(s["uid"]) if s and not s.get("imp") else None,
                                      "view_as": s.get("imp") if s else None})
            if route == "view-exit" and method == "POST":
                c = http.cookies.SimpleCookie(h.headers.get("Cookie", ""))
                if "pview" in c:
                    with self._slock:
                        self._sessions.pop(c["pview"].value, None)
                return self._json(h, {"ok": True}, set_cookie="pview=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            if route == "login" and method == "POST":
                return self._api_login(h)
            if route == "public" and method == "GET":
                # главная до входа: то же, что вкладка «Сервер» — готовая сводка из фона
                d = self._server_summary((q.get("lang") or [""])[0])
                return self._json(h, d, 200 if d.get("ok") else 503)
            if route == "admin-enter" and method == "POST":
                tok, s = self._session(h)
                if not s:
                    return self._json(h, {"error": "auth"}, 401)
                if s.get("imp"):
                    return self._json(h, {"error": "forbidden"}, 403)
                return self._api_admin_enter(h, s)
            tok, s = self._session(h)
            if not s:
                return self._json(h, {"error": "auth"}, 401)
            if route == "track" and method == "POST":
                return self._api_track(h, s)
            if route == "logout" and method == "POST":
                self._event(h, "logout", s["nick"], uid=s["uid"], sid=h._sid)
                with self._slock:
                    if (self._sessions.pop(tok, None) or {}).get("fp"):
                        d = self._remember_load()
                        d.pop(self._thash(tok), None)
                        self._remember_save(d)
                return self._json(h, {"ok": True}, set_cookie="psid=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
            if route == "refresh" and method == "POST":
                return self._api_refresh(h, s)
            if route in ("planet-share", "planet-chat") and method == "POST":
                if s.get("imp"):        # «глазами игрока» — только чтение
                    return self._json(h, {"ok": False, "error": "только просмотр"}, 403)
                d = (self._api_planet_share_set if route == "planet-share" else self._api_planet_chat_post)(h, s)
                return self._json(h, d, 200 if d.get("ok") else 400)
            if method != "GET":
                return self._json(h, {"error": "unknown"}, 404)
            if route == "server":
                d = self._server_summary((q.get("lang") or [""])[0])
                return self._json(h, d, 200 if d.get("ok") else 404)
            if route == "job":      # опрос хода задачи — в журнал активности не пишем
                h._nolog = True
                d = self._api_job_poll(s["uid"], q)
                if d.get("error") == "job_gone":
                    return self._json(h, d, 404)
            else:
                fn = getattr(self, "_api_" + route.replace("-", "_"), None)
                if not fn:
                    return self._json(h, {"error": "unknown"}, 404)
                if route in NO_JOB:
                    d = fn(s["uid"], q)
                else:       # долгий расчёт — клиенту номер задачи, дальше он следит за ходом по /api/job
                    d = self._run_job(s["uid"], h.path, route, lambda: fn(s["uid"], q))
            if isinstance(d, dict) and d.get("job"):
                return self._json(h, d, 202)
            if (q.get("lang") or [""])[0] == "en" and isinstance(d, dict) and route != "chat":
                d = _tr(d)
            if isinstance(d, (bytes, bytearray)):
                ttl = 86400 if route == "item-icons-png" else 60
                return self._send(h, 200, "image/png", bytes(d), {"Cache-Control": "private, max-age=%d" % ttl})
            return self._json(h, d, 200 if d.get("ok") else 404)
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: %s %s", method, getattr(h, "path", "?"))
            try:
                self._json(h, {"error": "internal"}, 500)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------- login
    def _api_login(self, h):
        ip = _cip(h)
        b = self._body(h)
        nick = str(b.get("nick") or "").strip()[:64]
        code = str(b.get("code") or "")
        key = "nick:" + nick.lower()
        ok, wait, what = self.guard.check(ip, key)
        if not ok:
            self._event(h, "login_blocked", nick, d="заблокировано %s ещё %d с" % (what, wait))
            return self._json(h, {"error": "throttled", "retry": wait}, 429)
        if not nick or not code or len(code) > 128:
            self._event(h, "login_fail", nick, d="пустой ник/пароль")
            return self._json(h, {"error": "bad_login"}, 403)
        world_dir = players.find_world_dir(self.cfg)
        uid = None
        if world_dir:
            for i, n in players.load_user_list(world_dir).items():
                if n.strip().lower() == nick.lower():
                    real = players.player_code(self.cfg, i) or ""
                    if real and secrets.compare_digest(real.encode("utf-8"), code.encode("utf-8")):
                        uid, nick = i, n
                        break
        if uid is None:
            known = world_dir and any(n.strip().lower() == nick.lower()
                                      for n in players.load_user_list(world_dir).values())
            self._event(h, "login_fail", nick, d="неверный пароль" if known else "нет такого ника")
            logging.info("playerweb: неудачный вход «%s» с %s", nick[:32], ip)
            self.guard.fail(ip, key, nick, "панель игроков")
            return self._json(h, {"error": "bad_login"}, 403)
        self.guard.ok(ip, key, nick, "панель игроков")
        tok = secrets.token_urlsafe(32)
        remember = bool(b.get("remember"))
        with self._slock:
            now = time.time()
            for t in [t for t, s in self._sessions.items() if s["exp"] < now]:
                self._sessions.pop(t, None)
            s = {"uid": uid, "nick": nick, "exp": now + (REMEMBER_TTL if remember else SESSION_TTL)}
            if remember:
                s.update(fp=self._code_fp(uid), chk=now)
                d = self._remember_load()
                d[self._thash(tok)] = {"uid": uid, "nick": nick, "exp": s["exp"], "fp": s["fp"]}
                self._remember_save(d)
            self._sessions[tok] = s
        self._event(h, "login_ok", nick, uid=uid, sid=self._thash(tok)[:10], d="запомнить" if remember else None)
        threading.Thread(target=self._personal_warm, args=(uid,), name="pw-login-warm", daemon=True).start()
        logging.info("playerweb: вход %s (#%s) с %s%s", nick, uid, ip, " (запомнить)" if remember else "")
        # без «запомнить» — кука живёт до закрытия браузера
        cookie = "psid=%s; Path=/; HttpOnly; SameSite=Strict" % tok
        if remember:
            cookie += "; Max-Age=%d" % REMEMBER_TTL
        return self._json(h, {"ok": True, "nick": nick}, set_cookie=cookie)

    def _api_track(self, h, s):
        """Действия в интерфейсе от браузера (вкладки, клики, ввод в поиск)."""
        h._nolog = True
        b = self._body(h)
        now = time.time()
        cnt = getattr(self, "_trk_cnt", {})
        c = cnt.get(h._sid)
        if not c or now - c[0] > 3600:
            c = cnt[h._sid] = [now, 0]
        self._trk_cnt = cnt
        for e in (b.get("ev") or [])[:60]:
            if not isinstance(e, dict) or c[1] >= 5000:
                break
            c[1] += 1
            self.act.write({"src": "player", "ev": "ui", "user": s["nick"], "uid": s["uid"], "ip": _cip(h),
                            "sid": h._sid, "a": str(e.get("a") or "")[:16], "tab": str(e.get("tab") or "")[:32],
                            "d": str(e.get("d") or "")[:300]})
        return self._json(h, {"ok": True})

    # ------------------------------------------------------------ вход в админку
    def _staff(self, uid):
        """Игрок с ролью выше обычной -> кнопка «Админка» (если включён /admin/ на этом порту)."""
        if not (self.web and self._pcfg().get("admin_proxy")):
            return None
        role = self.web.game_panel_role(uid)
        if not role or (GM_ONLY and role != "gm"):
            return None
        return {"role": role, "linked": self.web.auth.user_for_game(uid) is not None}

    def _api_admin_enter(self, h, s):
        """Вход в админку по ОТДЕЛЬНОМУ админскому паролю (первый раз — задать его)."""
        if not (self.web and self._pcfg().get("admin_proxy")):
            return self._json(h, {"error": "unknown"}, 404)
        ip = _cip(h)
        key = "gm:%s" % s["uid"]
        ok, wait, what = self.guard.check(ip, key)
        if not ok:
            self._event(h, "login_blocked", s["nick"], uid=s["uid"], sid=h._sid,
                        d="«Админка»: заблокировано %s ещё %d с" % (what, wait))
            return self._json(h, {"error": "throttled", "retry": wait}, 429)
        b = self._body(h)
        st, d, cookie = self.web.enter_as_game_user(h, s["uid"], s["nick"], str(b.get("password") or ""),
                                                   str(b.get("new_password") or ""), ip)
        self._event(h, "admin_enter", s["nick"], uid=s["uid"], sid=h._sid, st=st,
                    d="ok" if d.get("ok") else (d.get("error") or ("задать пароль" if d.get("need_setup") else "")))
        if d.get("error") == "bad_password":
            self.guard.fail(ip, key, s["nick"], "вход стаффа в админку")
        elif d.get("ok"):
            self.guard.ok(ip, key, s["nick"], "вход стаффа в админку")
        return self._json(h, d, st, set_cookie=cookie)

    # --------------------------------------------------------------------- api
    def _api_me(self, uid, q):
        """Своя карточка — белым списком из player_detail (без железа/страны/IP)."""
        d = self._detail(uid)
        if not d.get("ok"):
            return d
        p, a = d.get("profile") or {}, d.get("avatar") or {}

        def inv(rows):
            return [{"name": players.item_label(r.get("name")), "count": r.get("count"),
                     "durability": r.get("durability")} for r in rows or []]
        return {
            "ok": True, "id": d["id"], "name": d["name"], "online": d.get("online"),
            "profile": {k: p.get(k) for k in ("level", "clan_id", "clan_name", "clan_role", "clan_point",
                                              "rating", "playtime_h", "first_seen", "banned", "ban_expires_in_h")},
            "research": {k: (d.get("research") or {}).get(k)
                         for k in ("current", "current_name", "remaining_min", "done_count", "tech_list",
                                   "invested_h", "booster")},
            "position": self._with_map_names(d.get("position") or {}),
            "avatar": {"params": a.get("params"), "long_params": a.get("long_params"), "skills": a.get("skills"),
                       "abilities": a.get("abilities"),
                       "stash": inv(a.get("stash")), "carry": inv(a.get("carry")),
                       "stash_size": a.get("stash_size"), "carry_size": a.get("carry_size")},
            "sessions": {k: (d.get("sessions") or {}).get(k) for k in ("total", "total_h", "avg_min", "max_min")},
            "friends": self._friends(d.get("friends") or []),
            "deaths": ((d.get("activity") or {}).get("deaths") or [])[:20],
            "rewards": ((d.get("activity") or {}).get("rewards") or [])[:50],
        }

    def _friends(self, rows):
        """Друзья — как «Сейчас на сервере»: ник, уровень, клан, в игре ли."""
        wd = players.find_world_dir(self.cfg)
        if not wd or not rows:
            return []
        clans, online = players.load_clans(wd), players._online_now(wd)
        out = []
        for f in rows:
            raw = players._read_json(players._user_file(wd, f["id"])) or {} if f.get("id") is not None else {}
            c = clans.get(raw.get("clanId") or 0)
            out.append({"name": f.get("name"), "level": raw.get("unitLevel"),
                        "clan": c["name"] if c else "", "online": bool(online.get(f["id"]))})
        out.sort(key=lambda x: (not x["online"], -(x["level"] or 0), (x["name"] or "").lower()))
        return out

    _KIND_RU = {"planet": "планета", "satellite": "спутник", "asteroid": "астероид"}

    def _map_names(self):
        """{id карты: «Название (планета|спутник|астероид|станция)»} по всем звёздным системам
        (индекс космоса) и станциям; 0 — космос."""
        def build():
            labels = players.map_labels(self.cfg, self._sidx_path)
            names = {mp: "%s (%s)" % (v["name"], v["kind"]) if v.get("kind") in self._KIND_LABELS else v["name"]
                     for mp, v in labels.items() if mp and v.get("name")}
            # объекты системы 1 — и без файла карты (map_labels называет только существующие map*.dt)
            for o in self._star_objects(1).get("objects") or []:
                if o.get("name"):
                    names.setdefault(o["id"], "%s (%s)" % (o["name"], self._KIND_RU[o["kind"]])
                                     if o.get("kind") in self._KIND_RU else o["name"])
            return {"ok": bool(names), "names": names}
        return self._cached("map_names", 600, build, swr=3600).get("names") or {}

    _KIND_LABELS = ("планета", "спутник", "астероид", "станция")

    def _obj_name(self, mp):
        if mp == 0:
            return "Космос"
        return self._map_names().get(mp) or "карта %s" % mp

    def _visited(self, uid, raw=None):
        """Карты, где игрок бывал (журнал посадок панели) + где он сейчас."""
        v = players.visited_maps(self._vt_state, uid)
        if raw and raw.get("mapId"):
            v.add(raw["mapId"])
        v.discard(0)
        return v

    def _star_objects(self, st):
        """players.space_objects с замером (разбор большой системы — до десятков секунд)."""
        return self._timed("space:%s" % st, "Разбор звёздной системы %s" % st, "Parsing star system %s" % st,
                           lambda: players.space_objects(self.cfg, st))

    SPACE_INDEX_SEC = 3600

    def _space_index_loop(self):
        """Раз в час: индекс всех звёздных систем (space_index.json) — новые/изменённые star*.json
        разбираются, пропавшие удаляются. С паузой между файлами, чтобы не мешать игре."""
        if self._stop.wait(90):
            return
        while not self._stop.is_set():
            try:
                r = players.build_space_index(self.cfg, self._sidx_path, pause=0.02, stop=self._stop)
                if r.get("parsed") or r.get("removed"):
                    logging.info("playerweb: индекс космоса — систем %s, разобрано %s, удалено %s",
                                 r.get("stars"), r.get("parsed"), r.get("removed"))
            except Exception:  # noqa: BLE001
                logging.exception("playerweb: индекс космоса")
            if self._stop.wait(self.SPACE_INDEX_SEC):
                return

    def _space_stars(self):
        """Индекс систем с диска -> (диапазоны id [(min, max, star)], {star: запись})."""
        try:
            mt = os.path.getmtime(self._sidx_path)
        except OSError:
            return None
        if not self._sidx or self._sidx[0] != mt:
            d = players._read_json(self._sidx_path) or {}
            stars = {int(k): v for k, v in (d.get("stars") or {}).items()}
            rng = sorted((v["min"], v["max"], k) for k, v in stars.items() if v.get("min") is not None)
            self._sidx = (mt, rng, stars)
        return self._sidx[1], self._sidx[2]

    def _star_of(self, obj_id):
        """Звёздная система объекта космоса (= карты мира) по индексу; без индекса — система 1 и
        последняя добавленная (как раньше)."""
        ss = self._space_stars()
        if ss:
            import bisect
            rng = ss[0]
            i = bisect.bisect_right(rng, (obj_id, float("inf"), 0)) - 1
            if i >= 0 and rng[i][0] <= obj_id <= rng[i][1]:
                return rng[i][2]
            return None
        hit = self._space_index_fallback().get(obj_id)
        return hit[0] if hit else None

    def _space_index_fallback(self):
        def build():
            wd = players.find_world_dir(self.cfg)
            sg = players._read_json(os.path.join(wd, "Data", "world", "space_game.json")) if wd else {}
            stars = {1}
            if (sg or {}).get("curStarId"):
                stars.add(int(sg["curStarId"]))
            ids = {}
            for st in sorted(stars):
                for o in players.space_objects(self.cfg, st).get("objects") or []:
                    ids.setdefault(o["id"], (st, o))
            return {"ok": bool(ids), "ids": ids}
        return self._cached("space_index", 600, build).get("ids") or {}

    def _api_galaxy(self, uid, q):
        """Карта галактики «открывается» по мере клаймов и посадок: отдаются ТОЛЬКО системы, где у игрока
        есть участки или где он бывал (остальные на сервере отсекаются — исследование часть игры). Позиции — из заголовков
        star*.json; корабли — числом у открытых систем."""
        ss = self._space_stars()
        if not ss:
            return {"ok": True, "pending": True}
        stars = ss[1]
        mine = {}
        wd = players.find_world_dir(self.cfg)
        raw = players._read_json(players._user_file(wd, uid)) if wd else {}
        for t in (raw or {}).get("userTerritories") or []:
            st = self._star_of(t.get("mapId") or 0) if t.get("mapId") else None
            if st is not None:
                mine.setdefault(st, {"claims": 0, "ships": 0, "visited": 0, "shared": 0})["claims"] += 1
        for mp in self._visited(uid, raw):          # где садился — система тоже «открыта»
            st = self._star_of(mp)
            if st is not None:
                mine.setdefault(st, {"claims": 0, "ships": 0, "visited": 0, "shared": 0})["visited"] += 1
        for mp in self._shared_to(uid):             # и где поделились планетой
            st = self._star_of(mp)
            if st is not None:
                mine.setdefault(st, {"claims": 0, "ships": 0, "visited": 0, "shared": 0})["shared"] += 1
        for sh in self._my_ships(uid):
            if (sh.get("star") or 1) in mine:
                mine[sh.get("star") or 1]["ships"] += 1
        return {"ok": True,
                "mine": [{"star": k, "name": (stars.get(k) or {}).get("name"), "x": (stars.get(k) or {}).get("x"),
                          "y": (stars.get(k) or {}).get("y"), "claims": v["claims"], "ships": v["ships"],
                          "visited": v["visited"], "shared": v["shared"]}
                         for k, v in sorted(mine.items()) if (stars.get(k) or {}).get("x") is not None]}

    def _api_my_space(self, uid, q):
        """Мои планеты в космосе: где у меня участки, где я бывал (журнал посадок) и какими со мной
        поделились, по звёздным системам + мои корабли рядом. Прочие объекты не отдаются
        (исследование — часть игры)."""
        wd = players.find_world_dir(self.cfg)
        if not wd:
            return {"ok": False, "error": "каталог мира не найден"}
        raw = players._read_json(players._user_file(wd, uid)) or {}
        claims = collections.Counter(t.get("mapId") for t in raw.get("userTerritories") or [] if t.get("mapId"))
        visited = self._visited(uid, raw)
        shared = self._shared_to(uid)                  # map -> [ник, ...] кто поделился
        mine = self._shares_load().get(str(uid)) or {}
        names = players.load_user_list(wd)
        chat = self._pchat_index()
        systems, unknown = {}, []
        for mp in sorted(set(claims) | visited | set(shared)):
            n = claims.get(mp, 0)
            st = self._star_of(mp)
            objs = self._star_objects(st).get("objects") or [] if st is not None else []
            o = next((x for x in objs if x["id"] == mp), None)
            if not o:
                if n:
                    unknown.append({"map": mp, "claims": n})
                continue
            loc = (st,)
            own = bool(n) or mp in visited
            row = {"map": mp, "name": o["name"], "kind": o["kind"], "kind_ru": self._KIND_RU.get(o["kind"], ""),
                   "x": o["x"], "y": o["y"], "claims": n, "visited": mp in visited, "own": own,
                   "dist": round(math.hypot(o["x"], o["y"])), "chat": chat.get(mp) or {"n": 0, "last": 0}}
            if mp in shared:
                row["shared_by"] = shared[mp]
            sh = mine.get(str(mp))
            if own and sh:
                row["my_share"] = {"mode": sh["mode"], "to": [names.get(u) or "id %s" % u for u in sh.get("to") or []]}
            if o["kind"] == "satellite":
                # спутник висит у своей планеты (21–195 ед., планеты не движутся) — ближайшая планета
                par = min((p for p in objs if p["kind"] == "planet"),
                          key=lambda p: math.hypot(p["x"] - o["x"], p["y"] - o["y"]), default=None)
                if par and math.hypot(par["x"] - o["x"], par["y"] - o["y"]) < 1000:
                    row["parent"] = {"name": par["name"], "x": par["x"], "y": par["y"],
                                     "dist": round(math.hypot(par["x"], par["y"]))}
            systems.setdefault(loc[0], {"star": loc[0], "star_name": players.star_name(self.cfg, loc[0]),
                                        "objects": [], "ships": [], "far_ships": 0})["objects"].append(row)
        for sh in self._my_ships(uid):
            st = sh.get("star") or 1
            sy = systems.setdefault(st, {"star": st, "star_name": players.star_name(self.cfg, st),
                                         "objects": [], "ships": [], "far_ships": 0})
            far = math.hypot(sh["x"], sh["y"]) > 60_000      # в пути далеко от звезды — стрелкой на краю схемы
            sy["far_ships"] += 1 if far else 0
            sy["ships"].append({"id": sh["id"], "model": sh["model"], "x": sh["x"], "y": sh["y"], "near": sh.get("near"),
                                "moving": sh.get("moving"), "far": far})
        return {"ok": True, "systems": list(systems.values()), "unknown": unknown}

    # ------------------------------------------------------------ планеты: «поделиться» и комментарии
    # planet_shares.json: {"<uid владельца>": {"<карта>": {"mode": "friends"|"all"|"list", "to": [uid], "ts"}}}.
    # Делиться можно только своим (участки или бывал); видят: все / друзья владельца (friends.json игры) /
    # перечисленные. Комментарии к планете — всем, кому она видна (своя или поделились).
    SHARE_MODES = ("friends", "all", "list")

    def _shares_load(self):
        return players._read_json(self._share_path) or {}

    def _shared_to(self, uid):
        """{карта: [ник, ...]} — чем поделились с игроком (свои шары не в счёт)."""
        sh = self._shares_load()
        if not sh:
            return {}
        wd = players.find_world_dir(self.cfg)
        names = players.load_user_list(wd) if wd else {}
        friends = players.load_friends(wd) if wd else {}
        out = {}
        for owner, maps in sh.items():
            try:
                o = int(owner)
            except ValueError:
                continue
            if o == uid:
                continue
            fr = None
            for mp, r in (maps or {}).items():
                mode = r.get("mode")
                if mode == "friends":
                    if fr is None:
                        fr = {f.get("id") for f in friends.get(o) or []}
                    ok = uid in fr
                else:
                    ok = mode == "all" or (mode == "list" and uid in (r.get("to") or []))
                if ok:
                    out.setdefault(int(mp), []).append(names.get(o) or "id %s" % o)
        return out

    def _planet_access(self, uid, mp):
        """Видна ли игроку планета: своя (участки/бывал) или ею поделились. -> (своя, видна)."""
        wd = players.find_world_dir(self.cfg)
        raw = players._read_json(players._user_file(wd, uid)) if wd else {}
        own = mp in self._visited(uid, raw) or any(t.get("mapId") == mp for t in (raw or {}).get("userTerritories") or [])
        return own, own or mp in self._shared_to(uid)

    def _api_planet_share_set(self, h, s):
        b = self._body(h)
        try:
            mp = int(b.get("map"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad map"}
        mode = str(b.get("mode") or "")
        own, _ = self._planet_access(s["uid"], mp)
        if not own:
            return {"ok": False, "error": "делиться можно только своими планетами"}
        st = self._star_of(mp)
        if st is None or not any(o["id"] == mp for o in self._star_objects(st).get("objects") or []):
            return {"ok": False, "error": "это не планета"}
        to, bad = [], []
        if mode == "list":
            wd = players.find_world_dir(self.cfg)
            by_nick = {n.strip().lower(): i for i, n in players.load_user_list(wd).items()} if wd else {}
            for nk in (b.get("to") or [])[:100]:
                i = by_nick.get(str(nk).strip().lower())
                if i is None:
                    bad.append(str(nk)[:64])
                elif i != s["uid"] and i not in to:
                    to.append(i)
            if bad:
                return {"ok": False, "error": "нет таких игроков", "unknown": bad}
            if not to:
                return {"ok": False, "error": "укажите игроков"}
        elif mode not in self.SHARE_MODES and mode != "none":
            return {"ok": False, "error": "bad mode"}
        with self._share_lock:
            d = self._shares_load()
            mine = d.setdefault(str(s["uid"]), {})
            if mode == "none":
                mine.pop(str(mp), None)
            else:
                mine[str(mp)] = {"mode": mode, "to": to, "ts": int(time.time())}
            if not mine:
                d.pop(str(s["uid"]), None)
            tmp = self._share_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, separators=(",", ":"))
            os.replace(tmp, self._share_path)
        self._event(h, "planet_share", s["nick"], uid=s["uid"], sid=h._sid,
                    d="%s → %s%s" % (self._obj_name(mp), mode, (" (%d)" % len(to)) if to else ""))
        return {"ok": True}

    def _pchat_all(self):
        """{карта: [сообщение]} из planet_chat.jsonl — перечитывается при изменении файла."""
        try:
            stt = os.stat(self._pchat_path)
            sig = (stt.st_mtime, stt.st_size)
        except OSError:
            return {}, 0
        with self._pchat_lock:
            if self._pchat[0] != sig:
                by, last = {}, 0
                for ln in players._read_text(self._pchat_path).splitlines():
                    try:
                        m = json.loads(ln)
                    except ValueError:
                        continue
                    by.setdefault(m.get("map"), []).append(m)
                    last = max(last, m.get("id") or 0)
                self._pchat = (sig, by, last)
            return self._pchat[1], self._pchat[2]

    def pchat_admin(self, mp=None, q="", limit=500):
        """Для админки: комментарии к планетам (новые сверху), фильтр по карте и нику/тексту."""
        by, _ = self._pchat_all()
        rows = [m for k, v in by.items() if mp is None or k == mp for m in v]
        if q:
            ql = q.lower()
            rows = [m for m in rows if ql in (m.get("nick") or "").lower() or ql in (m.get("text") or "").lower()]
        rows.sort(key=lambda m: -m["id"])
        planets = sorted(({"map": k, "name": self._obj_name(k), "n": len(v)} for k, v in by.items() if v),
                         key=lambda x: -x["n"])
        return {"ok": True, "total": len(rows), "messages": rows[:limit], "planets": planets}

    def pchat_delete(self, ids=(), uid=None, mp=None):
        """Удалить сообщения по id или все сообщения автора (на одной планете или везде). -> удалённые."""
        ids = {int(i) for i in ids or ()}
        gone = []
        with self._pchat_lock:
            keep = []
            for ln in players._read_text(self._pchat_path).splitlines():
                try:
                    m = json.loads(ln)
                except ValueError:
                    continue
                if m.get("id") in ids or (uid is not None and m.get("uid") == uid and (mp is None or m.get("map") == mp)):
                    gone.append(m)
                else:
                    keep.append(ln)
            if gone:
                tmp = self._pchat_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write("".join(x + "\n" for x in keep))
                os.replace(tmp, self._pchat_path)
                self._pchat = (None, {}, 0)
        return gone

    def _pchat_index(self):
        by, _ = self._pchat_all()
        return {mp: {"n": len(v), "last": v[-1]["id"]} for mp, v in by.items() if v}

    def _api_planet_chat(self, uid, q):
        try:
            mp = int((q.get("map") or [""])[0])
            after = int((q.get("after") or ["0"])[0])
        except ValueError:
            return {"ok": False, "error": "bad map"}
        own, see = self._planet_access(uid, mp)
        if not see:
            return {"ok": False, "error": "нет доступа к этой планете"}
        by, _ = self._pchat_all()
        rows = [m for m in by.get(mp) or [] if m["id"] > after][-300:]
        return {"ok": True, "map": mp, "name": self._obj_name(mp), "total": len(by.get(mp) or []),
                "messages": [{"id": m["id"], "ts": m["ts"], "nick": m["nick"], "me": m["uid"] == uid, "text": m["text"]}
                             for m in rows]}

    def _api_planet_chat_post(self, h, s):
        b = self._body(h)
        try:
            mp = int(b.get("map"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad map"}
        text = str(b.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "пустое сообщение"}
        text = text[:PCHAT_MAX]
        _, see = self._planet_access(s["uid"], mp)
        if not see:
            return {"ok": False, "error": "нет доступа к этой планете"}
        now = time.time()
        if now - self._pchat_last.get(s["uid"], 0) < PCHAT_EVERY:
            return {"ok": False, "error": "слишком часто"}
        self._pchat_last[s["uid"]] = now
        _, last = self._pchat_all()
        with self._pchat_lock:
            m = {"id": max(last + 1, int(now * 1000)), "ts": int(now), "map": mp, "uid": s["uid"], "nick": s["nick"], "text": text}
            os.makedirs(os.path.dirname(self._pchat_path), exist_ok=True)
            with open(self._pchat_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
        self._event(h, "planet_chat", s["nick"], uid=s["uid"], sid=h._sid, d=self._obj_name(mp))
        return {"ok": True, "id": m["id"]}

    def _with_map_names(self, pos):
        names = self._map_names()

        def nm(mp):
            return "Космос" if mp == 0 else names.get(mp) or ("карта %s" % mp if mp is not None else "")
        pos = dict(pos)
        pos["map_name"] = nm(pos.get("map"))
        if pos.get("respawn"):
            pos["respawn"] = dict(pos["respawn"], map_name=nm(pos["respawn"].get("map")))
        pos["territories"] = [dict(t, map_name=nm(t.get("map"))) for t in pos.get("territories") or []]
        return pos

    def _api_tech_tree(self, uid, q):
        return self._cached("tech_tree", 600, lambda: players.tech_tree(self.cfg), swr=3600,
                            label=("Дерево технологий", "Technology tree"))

    def _api_craft_catalog(self, uid, q):
        return self._cached("craft_catalog", 600, lambda: players.craft_catalog(self.cfg), swr=3600,
                            label=("Каталог крафта", "Crafting catalog"))

    def _api_craft_calc(self, uid, q):
        items = []
        for part in ((q.get("items") or [""])[0])[:4000].split(","):
            it, _, n = part.rpartition("*")
            if not it:
                it, n = n, 1
            if it.strip():
                items.append((it.strip()[:80], n))
        return players.craft_calc(self.cfg, items, uid)

    def _api_craft_plan(self, uid, q):
        g = lambda k: (q.get(k) or [""])[0]
        return players.craft_plan(self.cfg, g("item")[:80], g("qty") or 1, uid, None)

    # ------------------------------------------------------------------ рынок
    def _market_build(self):
        """Из trade_report — только то, что и так видно в игре у терминала/магазина:
        что продают, за что, продавец и его клан, где стоит магазин. Без выручки,
        склада терминала, простоя и онлайна продавцов."""
        wd0 = players.find_world_dir(self.cfg)
        sig = self._market_sig(wd0) if wd0 else None
        self._market["t0"] = time.time()
        try:
            d = self._timed("market", "Рынок", "Market", lambda: players.trade_report(self.cfg))
            if d.get("ok"):
                names = self._map_names()
                offers = []
                for o in d.get("offers") or []:
                    where = "терминал"
                    if o.get("src") == "shop":
                        parts = (o.get("where") or "").replace("map ", "").replace(" @ ", ",").split(",")
                        try:
                            mp, x, y = (int(v) for v in parts[:3])
                            where = "магазин · %s · %d, %d" % ("Космос" if mp == 0 else names.get(mp) or "карта %d" % mp, x, y)
                        except ValueError:
                            where = "магазин"
                    offers.append({"src": o.get("src"), "owner_id": (o.get("owner") or {}).get("id"),
                                   "owner": (o.get("owner") or {}).get("name"), "clan": (o.get("owner") or {}).get("clan"),
                                   "where": where, "unit": o.get("unit"),
                                   "give": [{"name": x["name"], "count": x["count"]} for x in o.get("give") or []],
                                   "want": [{"name": x["name"], "count": x["count"]} for x in o.get("want") or []]})
                wd = players.find_world_dir(self.cfg)
                slugs = players.load_items(wd) if wd else {}
                it = lambda xs: [{"name": x["name"], "id": slugs.get(x.get("id")) or "", "count": x["count"]} for x in xs or []]
                self._price_snapshot(d, slugs)
                try:
                    self._vehicles = players.ground_vehicles(wd) if wd else []
                except Exception:  # noqa: BLE001
                    logging.exception("playerweb: транспорт на картах")
                names = self._map_names()
                self._trade_own = {
                    "terminals": [{"owner_id": t["owner"]["id"], "sales": t["sales"], "lots": t["lots"],
                                   "idle_h": t.get("idle_h"), "storage": it(t.get("storage"))}
                                  for t in d.get("terminals") or []],
                    "shops": [{"owner_id": sh["owner"]["id"], "sales": sh["sales"], "slots": sh["slots"],
                               "where": "%s · %d, %d" % ("Космос" if sh["map"] == 0 else names.get(sh["map"]) or "карта %s" % sh["map"], sh["x"], sh["y"]),
                               "map": sh["map"], "x": sh["x"], "y": sh["y"], "storage": it(sh.get("storage"))}
                              for sh in d.get("shops") or []]}
                self._market.update(data={"ok": True, "offers": offers}, ts=time.time(), sig=sig)
                self._dirty = True
                self._disk_save()       # рынок собирается минутами — сразу на диск
            else:
                logging.warning("playerweb: рынок — %s", d.get("error"))
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: рынок")
        finally:
            self._market["running"] = False

    def _price_snapshot(self, d, slugs):
        """Раз в час: цена 1 предмета по предложениям рынка -> logs/market_prices.jsonl
        {t, p: {предмет: {валюта: [мин, медиана, лотов]}}}. Только то, что видно у терминалов."""
        now = time.time()
        if self._price_last is None:
            self._price_last = 0
            for ln in players._read_text(self._price_path, tail_bytes=400_000).splitlines()[-1:]:
                try:
                    self._price_last = json.loads(ln).get("t", 0)
                except ValueError:
                    pass
        if now - self._price_last < PRICE_SNAPSHOT_SEC - 60:
            return
        rates = {}
        for o in d.get("offers") or []:
            if not o.get("unit") or not o.get("give") or not o.get("want"):
                continue
            g, w = slugs.get(o["give"][0]["id"]), slugs.get(o["want"][0]["id"])
            if g and w:
                rates.setdefault(g, {}).setdefault(w, []).append(float(o["unit"]))
        snap = {g: {w: [round(min(v), 4), round(players._median(v), 4), len(v)] for w, v in ws.items()}
                for g, ws in rates.items()}
        try:
            os.makedirs(os.path.dirname(self._price_path), exist_ok=True)
            with open(self._price_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": int(now), "p": snap}, ensure_ascii=False, separators=(",", ":")) + "\n")
            players._rotate(self._price_path, 20_000_000)
            self._price_last = now
        except OSError:
            logging.exception("playerweb: снимок цен")

    def _api_price_history(self, uid, q):
        """Без id — предметы, по которым были предложения (последняя цена); с id — ряд
        цен предмета в самой частой валюте."""
        want = (q.get("id") or [""])[0]
        snaps = []
        for ln in players._read_text(self._price_path, tail_bytes=20_000_000).splitlines():
            try:
                snaps.append(json.loads(ln))
            except ValueError:
                continue
        lab = lambda slug: players.item_label(slug) or slug
        if not want:
            last, cnt = {}, collections.Counter()
            for sn in snaps:
                for g, ws in (sn.get("p") or {}).items():
                    cnt[g] += 1
                    w, v = max(ws.items(), key=lambda kv: kv[1][2])
                    last[g] = {"id": g, "name": lab(g), "pay_id": w, "pay": lab(w), "min": v[0], "median": v[1],
                               "lots": v[2], "t": sn.get("t")}
            rows = sorted(last.values(), key=lambda r: r["name"].lower())
            for r in rows:
                r["points"] = cnt[r["id"]]
            return {"ok": True, "items": rows, "snapshots": len(snaps), "alerts": self._price_alerts(snaps),
                    "since": snaps[0]["t"] if snaps else None, "every_min": PRICE_SNAPSHOT_SEC // 60}
        pays = collections.Counter()
        for sn in snaps:
            for w, v in ((sn.get("p") or {}).get(want) or {}).items():
                pays[w] += v[2]
        if not pays:
            return {"ok": True, "id": want, "name": lab(want), "series": []}
        pay = pays.most_common(1)[0][0]
        series = [{"t": sn["t"], "min": v[0], "median": v[1], "lots": v[2]}
                  for sn in snaps for v in [((sn.get("p") or {}).get(want) or {}).get(pay)] if v]
        return {"ok": True, "id": want, "name": lab(want), "pay_id": pay, "pay": lab(pay), "series": series,
                "other_pays": [lab(w) for w in pays if w != pay]}

    @staticmethod
    def _price_alerts(snaps, min_change=0.5):
        """Резкие изменения медианной цены (в той же валюте): сейчас против ~суток и ~недели
        назад. |изменение| ≥ 50% — повод посмотреть (демпинг, перекачка ценностей через рынок)."""
        if len(snaps) < 2:
            return []
        now = snaps[-1]

        def at(age):
            best = None
            for sn in snaps:
                if sn.get("t", 0) <= now["t"] - age + 1800:
                    best = sn
            return best
        out = []
        for age, lab in ((86400, "сутки"), (7 * 86400, "неделю")):
            old = at(age)
            if not old or old is now:
                continue
            for g, ws in (now.get("p") or {}).items():
                for w, v in ws.items():
                    ov = ((old.get("p") or {}).get(g) or {}).get(w)
                    if not ov or not ov[1]:
                        continue
                    ch = (v[1] - ov[1]) / ov[1]
                    if abs(ch) >= min_change:
                        out.append({"id": g, "name": players.item_label(g) or g, "pay": players.item_label(w) or w,
                                    "was": ov[1], "now": v[1], "change": round(ch * 100), "period": lab,
                                    "lots": v[2], "since": old["t"]})
        out.sort(key=lambda a: -abs(a["change"]))
        return out[:50]

    # ------------------------------------------------------------ «глазами игрока» (GM)
    VIEW_TTL = 1800

    def make_view_link(self, uid, nick, admin):
        """Одноразовая ссылка (60 с) на панель игрока от имени игрока — только чтение."""
        t = secrets.token_urlsafe(24)
        now = time.time()
        self._view_links = {k: v for k, v in self._view_links.items() if v["exp"] > now}
        self._view_links[t] = {"uid": int(uid), "nick": nick, "admin": admin, "exp": now + 60}
        return t

    def _view_as(self, h, q):
        link = self._view_links.pop((q.get("t") or [""])[0], None)
        if not link or link["exp"] < time.time():
            return self._send(h, 403, "text/plain; charset=utf-8", "403: ссылка недействительна или устарела")
        tok = secrets.token_urlsafe(32)
        with self._slock:
            self._sessions[tok] = {"uid": link["uid"], "nick": link["nick"], "exp": time.time() + self.VIEW_TTL,
                                   "imp": link["admin"]}
        self._event(h, "view_as", link["nick"], uid=link["uid"], d="GM %s открыл панель глазами игрока" % link["admin"])
        if self.web:
            self.web.audit(_cip(h), link["admin"], "ГЛАЗАМИ ИГРОКА #%s (%s) — вход в панель игрока" % (link["uid"], link["nick"]))
        return self._send(h, 302, "text/plain", "", {
            "Location": "/", "Set-Cookie": "pview=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d" % (tok, self.VIEW_TTL)})

    # ------------------------------------------------------------ «где лежит?»
    def _api_where(self, uid, q):
        """Поиск по личному имуществу и хранилищам доступных станций."""
        full = self._where(uid)
        if not full.get("ok"):
            return full
        places = full["places"]
        wd = players.find_world_dir(self.cfg)
        if wd and players.mapdt is not None:
            stations = self._my_station_maps(wd, uid)
            if stations:
                maps = self._chest_maps(wd, {}, stations)
                station_ids = {mp["map"] for mp in maps}
                # Если у игрока уже был участок на станции, считаем его сундуки только один раз.
                places = [p for p in places if p.get("map") not in station_ids]
                places.extend(self._chest_places(maps))
        places = [dict(p) for p in places]
        t = ((q.get("q") or [""])[0]).strip().lower()
        if t:
            for p in places:
                p["items"] = [x for x in p["items"] if t in x["name"].lower() or t in (x["id"] or "").lower()]
            places = [p for p in places if p["items"]]
        return {"ok": True, "places": places, "total": self._where_totals(places),
                "market_pending": full["market_pending"]}

    @staticmethod
    def _where_totals(places):
        tot = collections.OrderedDict()
        for p in places:
            for x in p["items"]:
                k = x["id"] or x["name"]
                e = tot.setdefault(k, {"id": x["id"], "name": x["name"], "count": 0, "places": 0})
                e["count"] += x["count"]
                e["places"] += 1
        return sorted(tot.values(), key=lambda x: -x["count"])

    def _where_all(self, uid):
        wd = players.find_world_dir(self.cfg)
        if not wd:
            return {"ok": False, "error": "каталог мира не найден"}
        places = []

        def add(kind, where, rows):
            merged = collections.OrderedDict()
            for slug, name, n in rows:
                k = slug or name
                if k in merged:
                    merged[k]["count"] += n or 0
                else:
                    merged[k] = {"id": slug or "", "name": name or players.item_label(slug) or slug or "?", "count": n or 0}
            its = [x for x in merged.values() if x["count"]]
            if its:
                places.append({"kind": kind, "where": where, "items": its})

        det = self._detail(uid)
        a = (det.get("avatar") or {}) if det.get("ok") else {}
        self._stage("Где лежит: сундуки на участках", "Where is it: chests on plots")
        for key, kind, title in (("carry", "carry", "С собой"), ("stash", "stash", "Склад персонажа")):
            add(kind, title, [(r.get("name"), players.item_label(r.get("name")), r.get("count")) for r in a.get(key) or []])
        raw = players._read_json(players._user_file(wd, uid)) or {}
        if players.mapdt is not None:
            places.extend(self._chest_places(self._chest_maps(wd, raw, {})))
        if self._market["data"]:
            for t in self._trade_own["terminals"]:
                if t["owner_id"] == uid:
                    add("terminal", "Склад торгового терминала", [(x.get("id"), x["name"], x["count"]) for x in t["storage"]])
            for sh in self._trade_own["shops"]:
                if sh["owner_id"] == uid:
                    add("shop", "Магазин · " + sh["where"], [(x.get("id"), x["name"], x["count"]) for x in sh["storage"]])
        self._count(None, None)
        self._stage("Где лежит: корабли", "Where is it: ships")
        for sh in self._my_ships(uid):
            add("ship", "Корабль «%s» · %s" % (sh["model"], sh["near"] or "космос"),
                [(x.get("id"), x["name"], x["count"]) for x in sh["cargo"]])
        return {"ok": True, "places": places, "market_pending": not self._market["data"]}

    # ------------------------------------------------------------ мои корабли
    def _my_ships(self, uid):
        fl = self._cached("fleet", 60, lambda: players.space_fleet(self.cfg), swr=600,
                          label=("Корабли в космосе", "Ships in space"))
        me = next((o for o in fl.get("owners") or [] if o.get("id") == uid), None)
        return [{"id": sh["id"], "model": sh["model"], "star": sh.get("star"), "star_name": sh.get("star_name"),
                 "x": round(sh["x"]), "y": round(sh["y"]),
                 "moving": sh.get("moving"), "speed": sh.get("speed"), "health": sh.get("health"),
                 "crew": sh.get("aboard"), "cargo": sh.get("cargo") or [],
                 "near": sh.get("near"), "near_dist": sh.get("near_dist")}
                for sh in (me or {}).get("ships") or []]

    def _api_my_transport(self, uid, q):
        """Весь свой транспорт: ракеты в космосе (в полёте / стоит у планеты / в открытом
        космосе), наземный и водный на картах, и в чём сейчас сидит аватар."""
        wd = players.find_world_dir(self.cfg)
        if not wd:
            return {"ok": False, "error": "каталог мира не найден"}
        blocks, items = players._load_blocks(wd), players.load_items(wd)
        names = self._map_names()
        lab = lambda t: players._block_label(blocks.get(t)) or ("#%s" % t)
        ships = []
        for sh in self._my_ships(uid):
            # приземлившаяся ракета остаётся объектом космоса со скоростью 0 на координатах планеты
            # (на карты планет игра её не переносит — проверено на рабочем сервере: блоков транспорта в block нет, стоящий транспорт — в MapCell.Box)
            nd = sh.get("near_dist")
            if sh.get("moving"):
                st = "flight"
            elif sh.get("near") and nd is not None and nd <= 300:
                st = "landed"
            elif sh.get("near") and nd is not None and nd <= 2000:
                st = "parked"
            else:
                st = "open"
            ships.append(dict(sh, status=st))
        order = {"landed": 0, "parked": 1, "open": 2, "flight": 3}
        ships.sort(key=lambda x: order.get(x["status"], 9))
        ground = []
        for v in (self._vehicles or []):
            if v.get("owner") != uid:
                continue
            ground.append({"name": lab(v["box_type"]), "slug": blocks.get(v["box_type"]) or "",
                           "map": v["map"], "map_name": names.get(v["map"]) or ("карта %s" % v["map"]),
                           "x": v["x"], "y": v["y"], "energy": v.get("energy"), "health": v.get("health"),
                           "units": v.get("units"),
                           "cargo": [{"id": items.get(c["type"]) or "", "name": players.item_label(items.get(c["type"])) or "#%s" % c["type"],
                                      "count": c["count"]} for c in v.get("cargo") or []]})
        inside = None
        raw = players._read_json(players._user_file(wd, uid)) or {}
        if raw.get("unitId") is not None:
            un = players._read_json(os.path.join(wd, "Data", "units", "unit%s.json" % raw["unitId"])) or {}
            box = un.get("box") or {}
            if isinstance(box, dict) and box.get("transport"):
                mp = un.get("mapId")
                inside = {"name": lab(box.get("type")), "map": mp,
                          "where": "Космос" if mp == 0 else (names.get(mp) or "карта %s" % mp)}
        return {"ok": True, "ships": ships, "ground": ground, "inside": inside,
                "ground_pending": self._vehicles is None}

    def _api_my_ships(self, uid, q):
        fl = self._cached("fleet", 60, lambda: players.space_fleet(self.cfg), swr=600,
                          label=("Корабли в космосе", "Ships in space"))
        if not fl.get("ok"):
            return {"ok": False, "error": fl.get("error") or "нет данных о космосе"}
        stations = [{k: v for k, v in st.items() if k != "owner"} for st in fl.get("stations") or []
                    if (st.get("owner") or {}).get("id") == uid]
        return {"ok": True, "ships": self._my_ships(uid), "stations": stations,
                "note": "позиции — на момент последнего сохранения мира сервером"}

    # ------------------------------------------------------------ сезонный рейтинг
    def _api_my_rating(self, uid, q):
        wd = players.find_world_dir(self.cfg)
        if not wd:
            return {"ok": False, "error": "каталог мира не найден"}
        raw = players._read_json(os.path.join(wd, "Data", "users", "rating.json"), default={}) or {}
        # в рейтинге — только те, у кого есть очки в этом сезоне (с нулём место не присваивается)
        rows = sorted((u for u in raw.get("users") or [] if (u.get("orderRating") or 0) > 0),
                      key=lambda u: -(u.get("orderRating") or 0))
        tiers = players.REWARD_TIERS
        paid = sum(1 for r in tiers if r > 0)
        i = next((k for k, u in enumerate(rows) if u.get("userId") == uid), None)
        rewards = []
        for ln in players._read_text(os.path.join(wd, "Logs", "reward_order.txt")).splitlines():
            m = players._REWARD_RX.match(ln)
            if m and int(m.group(2)) == uid:
                rewards.append({"ts": m.group(1), "reward": int(m.group(3))})
        last_payout = None
        for ln in players._read_text(os.path.join(wd, "Logs", "reward_order.txt"), tail_bytes=4000).splitlines()[-1:]:
            m = players._REWARD_RX.match(ln)
            last_payout = m.group(1) if m else None
        out = {"ok": True, "of": len(rows), "prize_places": paid, "tiers": list(tiers[:paid]),
               "rewards": rewards[::-1][:20], "last_payout": last_payout}
        if i is None:
            out.update(place=None, points=0,
                       to_prize=(rows[min(paid, len(rows)) - 1].get("orderRating") or 0) + 1 if rows else None)
            return out
        mine = rows[i].get("orderRating") or 0
        out.update(place=i + 1, points=mine, reward=tiers[i] if i < len(tiers) else 0,
                   to_next=(rows[i - 1].get("orderRating") or 0) - mine + 1 if i > 0 else None,
                   to_prize=(rows[paid - 1].get("orderRating") or 0) - mine + 1 if i >= paid else None,
                   ahead_by=mine - (rows[i + 1].get("orderRating") or 0) if i + 1 < len(rows) else None)
        return out

    # ------------------------------------------------------------ мой журнал
    def _api_journal(self, uid, q):
        return self._cached(("journal", uid), 60, lambda: self._journal(uid), label=("Мой журнал: собираю события", "My journal: collecting events"))

    def _journal(self, uid):
        """Лента своих событий из журналов сервера и панели: изученные техи, ускорители,
        смена исследования, уровни, клан, смерти, награды сезона, роли, снос участков,
        игровые сессии. Новые сверху."""
        wd = players.find_world_dir(self.cfg)
        if not wd:
            return {"ok": False, "error": "каталог мира не найден"}
        ev = []

        def add(ts, kind, label, detail="", epoch=None):
            # label — фиксированная фраза (переводится в браузере), detail — данные
            ev.append({"t": int(epoch if epoch is not None else _epoch(ts)), "kind": kind, "label": label,
                       "detail": "" if detail is None else str(detail)})
        tl = lambda tid: players.tech_label(wd, tid)
        for ln in players._read_text(self._tt_log, tail_bytes=20_000_000).splitlines():
            if '"uid": %d,' % uid not in ln:
                continue
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("uid") != uid:
                continue
            k = e.get("kind")
            if k == "tech_gained":
                add(e["ts"], "tech", "Изучено", ", ".join(tl(x) for x in e.get("techs") or []) +
                    (" (Σ %s)" % e.get("total") if e.get("total") is not None else ""))
            elif k == "booster_spent":
                add(e["ts"], "booster", "Потрачено ускорителей", "%s → %s" % (e.get("delta"), e.get("left")))
            elif k == "booster_gained":
                add(e["ts"], "booster", "Получено ускорителей", "+%s = %s" % (e.get("delta"), e.get("total")))
            elif k == "research_changed":
                add(e["ts"], "research", "Исследование", "%s → %s" % (tl(e.get("from")) if e.get("from") else "—",
                                                                       tl(e.get("to")) if e.get("to") else "—"))
        raw = players._read_json(players._user_file(wd, uid)) or {}
        my_clan = raw.get("clanId") or 0
        for ln in players._read_text(self._ct_events, tail_bytes=10_000_000).splitlines():
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            k = e.get("kind")
            if e.get("uid") == uid and k in ("joined", "left", "role"):
                lab = {"joined": "Вступил в клан", "left": "Покинул клан", "role": "Новая роль в клане"}[k]
                det = e.get("clan_name", "") + (": %s → %s" % (e.get("was"), e.get("role")) if k == "role" else "")
                add(e["ts"], "clan", lab, det)
            elif my_clan and e.get("clan") == my_clan and k == "tech":
                add(e["ts"], "clan", "Клан изучил", e.get("label") or e.get("tech"))
        last_lvl = None
        for ln in players._read_text(self._hist_path, tail_bytes=30_000_000).splitlines():
            try:
                p = json.loads(ln)
            except ValueError:
                continue
            v = (p.get("u") or {}).get(str(uid))
            if v:
                if last_lvl is not None and v[0] > last_lvl:
                    add(None, "level", "Новый уровень", v[0], epoch=p["t"])
                last_lvl = v[0]
        det = players.player_detail(self.cfg, uid)
        act = (det.get("activity") or {}) if det.get("ok") else {}
        DEAD = {"kill": "Гибель", "reset_position": "Сброс позиции", "satiety": "Смерть от голода",
                "oxygen": "Смерть от удушья", "gas": "Смерть от газа", "moss": "Смерть от мха"}
        for d in act.get("deaths") or []:
            add(d["ts"], "death", DEAD.get(d.get("event"), "Смерть"), "" if d.get("event") in DEAD else d.get("event"))
        for r in act.get("rewards") or []:
            add(r["ts"], "reward", "Награда сезонного рейтинга", "+%s" % r["reward"])
        for r in act.get("role_grants") or []:
            if r.get("as_target"):
                add(None, "role", "Выдана роль в игре", r.get("role"), epoch=0)
        for e in players.visit_track_read(self._vt_log, uid=uid, limit=5000, tech_log=self._tt_log)["events"]:
            k, f, t = e.get("kind"), e.get("from"), e.get("to")
            if k == "landing":
                add(None, "travel", "Первая посадка" if e.get("first") else "Посадка", self._obj_name(t), epoch=_epoch(e.get("ts")))
            elif k == "takeoff":
                add(None, "travel", "Взлёт в космос", self._obj_name(f), epoch=_epoch(e.get("ts")))
            else:
                add(None, "travel", "Перелёт (впервые)" if e.get("first") else "Перелёт",
                    "%s → %s" % (self._obj_name(f), self._obj_name(t)), epoch=_epoch(e.get("ts")))
        for l in act.get("land_deletions") or []:
            add(l["ts"], "land", "Снесён участок", "%s · %s, %s" % (self._map_names().get(l["map"]) or l["map"], l["x"], l["y"]))
        try:
            _, evs = players.parse_analytics(os.path.join(wd, "analytics.txt"))
        except Exception:  # noqa: BLE001
            evs = []
        start = None
        for e in evs:
            if e.get("id") != uid or not e.get("epoch"):
                continue
            if e["kind"] == "register":
                add(None, "session", "Регистрация на сервере", epoch=e["epoch"])
            elif e["kind"] == "enter":
                start = e["epoch"]
            elif e["kind"] == "exit" and start:
                add(None, "session", "Игровая сессия", max(1, round((e["epoch"] - start) / 60)), epoch=start)
                start = None
        if start:
            add(None, "session", "Сейчас в игре", epoch=start)
        ev = [x for x in ev if x["t"] > 0] + [x for x in ev if x["t"] <= 0]
        ev.sort(key=lambda x: -x["t"])
        kinds = collections.Counter(x["kind"] for x in ev)
        return {"ok": True, "events": ev[:1500], "total": len(ev), "kinds": kinds}

    def _api_market(self, uid, q):
        m = self._market
        now = time.time()
        if now - m["ts"] > MARKET_CACHE_SEC and not m["running"]:
            wd = players.find_world_dir(self.cfg)
            if not m["data"] or (wd and self._market_sig(wd) != m.get("sig")):    # ничего не менялось — не пересобираем
                m["running"] = True
                threading.Thread(target=self._market_build, name="pw-market", daemon=True).start()
        if not m["data"]:
            el = time.time() - (m.get("t0") or time.time()) if m["running"] else 0
            eta = self._tim.get("market")
            return {"ok": True, "pending": True, "elapsed": round(el), "left": round(eta - el) if eta else None,
                    "warm": {"done": self._warm["done"], "total": self._warm["total"]} if self._warm["run"] else None}
        out = []
        for o in m["data"]["offers"]:
            o = dict(o)
            o["mine"] = o.pop("owner_id") == uid
            out.append(o)
        return {"ok": True, "offers": out, "age_s": int(now - m["ts"]), "refreshing": m["running"]}

    def _api_my_trade(self, uid, q):
        """Своя торговля: терминал, магазины, свои лоты (из того же фонового прохода)."""
        m = self._market
        if not m["data"]:
            return {"ok": True, "pending": True}
        strip = lambda r: {k: v for k, v in r.items() if k != "owner_id"}
        mine = [dict(o, mine=True) for o in m["data"]["offers"] if o.get("owner_id") == uid]
        return {"ok": True, "age_s": int(time.time() - m["ts"]),
                "terminals": [strip(t) for t in self._trade_own["terminals"] if t["owner_id"] == uid],
                "shops": [strip(sh) for sh in self._trade_own["shops"] if sh["owner_id"] == uid],
                "offers": [{k: v for k, v in o.items() if k != "owner_id"} for o in mine]}

    # ------------------------------------------------------------ иконки предметов
    def _icons(self):
        """Атлас иконок (``build_item_icons.py`` → item_icons.png/.json в base_dir).
        Графика игры в репозиторий не кладётся — нет файлов, нет и иконок."""
        pj = os.path.join(self._base, "item_icons.json")
        try:
            mt = os.path.getmtime(pj)
        except OSError:
            return None
        hit = self._cache.get("icons")
        if hit and hit[0] == mt:
            return hit[1]
        d = players._read_json(pj) or {}
        # подписи на русском -> slug: многие ответы API отдают предметы по имени
        d["label"] = {players.item_label(k): k for k in d.get("idx") or {}}
        d["label"].update({game_i18n.ITEM_EN[k]: k for k in d.get("idx") or {} if game_i18n.ITEM_EN.get(k)})
        d["ok"] = True
        d["v"] = int(mt)      # версия в URL картинки: пересобрали атлас — браузер не возьмёт старый из кэша
        self._cache["icons"] = (mt, d)
        return d

    def _api_item_icons(self, uid, q):
        return self._icons() or {"ok": True, "none": True}

    def _api_item_icons_png(self, uid, q):
        try:
            with open(os.path.join(self._base, "item_icons.png"), "rb") as f:
                return f.read()
        except OSError:
            return {"ok": False, "error": "нет атласа иконок"}

    # ------------------------------------------------------------------ история
    def _api_history(self, uid, q):
        """Мои графики по часовым снимкам + техи задним числом из журнала трекинга."""
        pts = []
        for ln in players._read_text(self._hist_path, tail_bytes=30_000_000).splitlines():
            try:
                p = json.loads(ln)
            except ValueError:
                continue
            v = (p.get("u") or {}).get(str(uid))
            if v:
                pts.append({"t": p["t"], "level": v[0], "rating": v[1], "techs": v[2], "play_h": v[3], "research_h": v[4]})
        # техи до начала снимков — восстановить назад от первого снимка по tech_gained
        wd = players.find_world_dir(self.cfg)
        raw = players._read_json(players._user_file(wd, uid)) if wd else {}
        n = len(raw.get("techList") or [])
        gains = []
        for ln in players._read_text(self._tt_log, tail_bytes=20_000_000).splitlines():
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("uid") == uid and e.get("kind") == "tech_gained":
                try:
                    gains.append((_epoch(e["ts"]), int(e.get("count") or 0)))
                except (KeyError, TypeError, ValueError):
                    continue
        tser, cur = [{"t": int(time.time()), "v": n}], n
        for ts, c in sorted(gains, reverse=True):
            tser.append({"t": int(ts), "v": cur})
            cur -= c
            tser.append({"t": int(ts) - 1, "v": cur})
        tser.reverse()
        return {"ok": True, "points": pts, "techs": tser,
                "since": pts[0]["t"] if pts else None}

    # ---------------------------------------------------------------- справочник
    _STAT_RU = [("stack", "В стопке"), ("durability", "Прочность"), ("damage", "Урон"), ("speedAttack", "Скорость атаки"),
                ("rangeAttack", "Дальность"), ("countAttack", "Атак"), ("shield", "Щит"), ("nutrition", "Питательность"),
                ("eat", "Сытость"), ("energy", "Энергия"), ("accelerationMining", "Ускорение добычи"),
                ("countMining", "Добыча за удар"), ("engineFuel", "Топливо двигателя"), ("itemFuel", "Топливо"),
                ("transportSlot", "Слотов транспорта"), ("clothes", "Одежда")]

    def _api_handbook(self, uid, q):
        """Без ?item — список предметов; с ?item=<slug> — карточка: свойства, как
        получить (рецепт/станок, техи), куда идёт, сколько лотов на рынке."""
        wd = players.find_world_dir(self.cfg)
        if not wd:
            return {"ok": False, "error": "каталог мира не найден"}
        by_id, by_name = players._items_full(wd)
        slug = (q.get("item") or [""])[0][:80]
        if not slug:
            return self._cached("handbook", 600, lambda: {"ok": True, "items": sorted(
                ({"id": d["name"], "name": players.item_label(d["name"])} for d in by_id.values() if d.get("name")),
                key=lambda x: x["name"].lower())})
        d = by_name.get(slug)
        if not d:
            return {"ok": False, "error": "нет такого предмета"}
        cd = players._craft_data(wd) or {"recipes": {}, "machine": {}, "uses": {}}
        known = set((players._read_json(players._user_file(wd, uid)) or {}).get("techList") or [])
        r = cd["recipes"].get(slug)
        recipe = None
        if r:
            recipe = {"out": r["count"], "time": r["time"], "workbench": players.item_label(r["workbench"]) if r["workbench"] else "",
                      "tech": players.tech_label(wd, r["tech"]) if r["tech"] else "", "tech_known": (r["tech"] in known) if r["tech"] else None,
                      "res": [{"id": rid, "name": players.item_label(rid), "n": n} for rid, n in r["res"]]}
        mach = [{"machine": players.item_label(mid), "machine_id": mid, "from": players.item_label(mat), "from_id": mat, "energy": en}
                for mid, mat, en in cd["machine"].get(slug) or []]
        uses = sorted({u for u in cd["uses"].get(slug) or []}, key=lambda u: players.item_label(u).lower())
        stats = [[lbl, d[k]] for k, lbl in self._STAT_RU if d.get(k) not in (None, 0, False, "")]
        label = players.item_label(slug)
        mk = self._market["data"]
        on_market = None
        if mk:
            on_market = {"sell": sum(1 for o in mk["offers"] if any(x["name"] == label for x in o["give"])),
                         "buy": sum(1 for o in mk["offers"] if any(x["name"] == label for x in o["want"]))}
        en = (q.get("lang") or [""])[0] == "en"
        info = (game_i18n.ITEM_INFO_EN if en else game_i18n.ITEM_INFO_RU).get(slug) or ""
        return {"ok": True, "id": slug, "name": label, "info": info, "stats": stats, "recipe": recipe, "machine": mach,
                "used_in": [{"id": u, "name": players.item_label(u)} for u in uses],
                "flags": [f for k, f in (("isProduct", "еда"), ("isBuff", "ингредиент микстур"), ("isPlant", "растение"),
                                         ("isClothes", "одежда"), ("tool", "инструмент"), ("build", "строится"),
                                         ("isMachineWeapon", "оружие техники")) if d.get(k)],
                "on_market": on_market}

    # ---------------------------------------------------------------------- чат
    CHAT_PAGE = 60

    def _private_rows(self, wd, me):
        """Мои личные сообщения (от меня и мне), по порядку файла. Кэш по mtime."""
        path = os.path.join(wd, "Logs", "chat_privat.txt")
        try:
            mt = os.path.getmtime(path)
        except OSError:
            return []
        hit = self._cache.get(("priv", me))
        if hit and hit[0] == mt:
            return hit[1]
        rows = []
        for ln in players._read_text(path).splitlines():
            m = players._PRIV_RX.match(ln)
            if m and me and (m.group(2) == me or m.group(3) == me):
                out = m.group(2) == me
                rows.append({"ts": m.group(1), "nick": m.group(2), "to": m.group(3), "text": m.group(4),
                             "out": out, "with": m.group(3) if out else m.group(2)})
        self._cache[("priv", me)] = (mt, rows)
        return rows

    def _page(self, rows, q):
        """Страница сообщений (по времени, старые сверху): последние CHAT_PAGE;
        ?before=i — более старые, чем #i; ?after=i — новее #i (для обновления).
        Каждому сообщению — его номер ``i`` в этом (отфильтрованном) списке."""
        g = lambda k: (q.get(k) or [""])[0]
        n = len(rows)
        try:
            if g("after") != "":
                a = int(g("after")) + 1
                lo, hi = max(0, a), n
            elif g("before") != "":
                hi = max(0, min(n, int(g("before"))))
                lo = max(0, hi - self.CHAT_PAGE)
            else:
                lo, hi = max(0, n - self.CHAT_PAGE), n
        except ValueError:
            lo, hi = max(0, n - self.CHAT_PAGE), n
        return {"total": n, "more": lo > 0, "messages": [dict(r, i=k) for k, r in enumerate(rows[lo:hi], lo)]}

    def _api_chat(self, uid, q):
        """Общие каналы — целиком; клановый — только сообщения нынешних участников
        моего клана (в логе игры клановые чаты всех кланов в одном файле, клан у
        строки не записан); личные — только мои: без ?with — список бесед, с ?with=ник —
        переписка с ним. Сообщения — страницами (см. _page)."""
        wd = players.find_world_dir(self.cfg)
        if not wd:
            return {"ok": False, "error": "каталог мира не найден"}
        ch = (q.get("ch") or ["global"])[0]
        qq = ((q.get("q") or [""])[0] or "").strip().lower()[:80]
        names = players.load_user_list(wd)
        me = names.get(uid)
        if ch == "private":
            rows = self._private_rows(wd, me)
            who = (q.get("with") or [""])[0]
            if not who:                      # список бесед
                conv = collections.OrderedDict()
                for r in rows:
                    c = conv.setdefault(r["with"], {"with": r["with"], "count": 0, "hit": not qq or qq in r["with"].lower()})
                    c["count"] += 1
                    c.update(last_ts=r["ts"], last_text=r["text"], last_out=r["out"])
                    if qq and qq in r["text"].lower():
                        c["hit"] = True
                lst = [c for c in conv.values() if c.pop("hit")]
                lst.sort(key=lambda c: -_epoch(c["last_ts"]))
                return {"ok": True, "ch": ch, "conversations": lst}
            rows = [r for r in rows if r["with"] == who]
        else:
            if ch not in ("global", "global2", "ru", "clan"):
                return {"ok": False, "error": "нет такого канала"}
            rows = [r for r in players._all_chat(wd) if r["channel"] == ch]
            if ch == "clan":
                cid = self._my_clan_id(uid)
                c = next((x for x in players._clans_raw(wd) if x.get("id") == cid), None) if cid else None
                mates = {names.get(u.get("userId")) for u in (c or {}).get("users") or []}
                rows = [r for r in rows if r["nick"] in mates] if c else []
            rows = [{"ts": r["ts"], "nick": r["nick"], "text": r["text"], "out": r["nick"] == me} for r in rows]
        if qq:
            rows = [r for r in rows if qq in r["text"].lower() or qq in r["nick"].lower()]
        d = self._page(rows, q)
        d.update(ok=True, ch=ch)
        return d

    # ------------------------------------------------------------------ сундуки
    def _containers_refresh(self, wd, mp):
        """Разобрать хранилища карты (map<N>.dt — секунды, на больших картах до ~30 с);
        не больше одного разбора на карту одновременно."""
        key = ("containers", mp)
        with self._map_lock:
            if key in self._map_busy:
                return None
            self._map_busy.add(key)
            self._busy_t[key] = time.time()
        try:
            path = os.path.join(wd, "Data", "maps", "map%d.dt" % mp)
            mt = self._map_file_mt(wd, mp)
            nm = self._mname(mp)
            d = self._timed("containers:%d" % mp, "Сундуки: карта «%s»" % nm, "Chests: map «%s»" % nm,
                            lambda: players.mapdt.list_containers(path, world_dir=wd, item_names=players.load_items(wd),
                                                                  cap=10 ** 6, min_items=1))
            if d.get("ok"):
                ts = time.time()
                self._cache[key] = (ts, d)
                self._file_mt[("containers", mp)] = mt
                self._disk_map_save("cont", mp, mt, ts, d)
            return d
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: хранилища карты %s", mp)
            return None
        finally:
            with self._map_lock:
                self._map_busy.discard(key)

    def _map_containers(self, wd, mp):
        """Все непустые хранилища карты, общий кэш: устаревшее отдаётся сразу, свежее
        собирается в фоне; ждать приходится только самый первый раз (фоновый цикл
        заранее греет карты участков тех, у кого открыта панель)."""
        key = ("containers", mp)
        if key not in self._cache:
            self._disk_map_get("cont", mp)
        hit = self._cache.get(key)
        if hit:
            if key not in self._map_busy and self._stale("containers", wd, mp):
                threading.Thread(target=self._containers_refresh, args=(wd, mp), daemon=True).start()
            return hit[1]
        if key in self._map_busy:       # кто-то уже разбирает эту карту — дождаться
            nm = self._mname(mp)
            self._busy_wait(key, "containers:%d" % mp, "Сундуки: карта «%s» уже разбирается" % nm,
                            "Chests: map «%s» is being parsed" % nm, 180)
        hit = self._cache.get(key)
        return hit[1] if hit else (self._containers_refresh(wd, mp) or {"ok": False})

    @staticmethod
    def _my_station_maps(wd, uid, raw=None):
        if raw is None:
            raw = players._read_json(players._user_file(wd, uid)) or {}
        clan_id = raw.get("clanId") or 0
        maps = {}
        for mp, station in players.station_records(wd):
            station_clan = station.get("clanId") or 0
            if not isinstance(station_clan, int):
                continue
            if station_clan > 0:
                if station_clan != clan_id:
                    continue
                kind = "clan"
            elif station.get("userId") == uid:
                kind = "personal"
            else:
                continue
            maps[mp] = {"name": station.get("name") or "#%s" % mp, "station": kind}
        return maps

    @staticmethod
    def _chest_places(maps):
        for mp in maps:
            for c in mp["containers"]:
                yield {"kind": "ground" if c["ground"] else "chest",
                       "where": "%s · %s · %d, %d" % (mp["name"], c["what"], c["x"], c["y"]),
                       "map": mp["map"], "station": mp.get("station"), "items": c["items"]}

    def _api_my_chests(self, uid, q):
        wd = players.find_world_dir(self.cfg)
        if not wd or players.mapdt is None:
            return {"ok": False, "error": "каталог мира не найден"}
        raw = players._read_json(players._user_file(wd, uid)) or {}
        stations = self._my_station_maps(wd, uid, raw)
        return {"ok": True, "maps": self._chest_maps(wd, raw, stations)}

    def _chest_maps(self, wd, raw, stations):
        """Хранилища и предметы на земле на своих участках и по всей доступной станции."""
        mine = {}
        for t in raw.get("userTerritories") or []:
            p = t.get("pos") or {}
            if t.get("mapId") is not None and p.get("x") is not None:
                mine.setdefault(t["mapId"], set()).add((int(p["x"]), int(p["y"])))
        map_ids = sorted(mine.keys() | stations.keys())
        if not map_ids:
            return []
        blocks, items = players._load_blocks(wd), players.load_items(wd)
        names = self._map_names() if mine else {}
        out = []
        for i, mp in enumerate(map_ids):
            self._count(i, len(map_ids))
            blk = mine.get(mp, ())
            station = stations.get(mp)
            d = self._map_containers(wd, mp)
            if not d.get("ok"):
                continue
            rows = []
            for c in d.get("containers") or []:
                if c["slot"] == "underground" or (not station and (c["x"] // 8, c["y"] // 8) not in blk):
                    continue
                bslug = blocks.get(c.get("block")) if c.get("block") is not None else None
                what = players.item_label(bslug) if bslug and bslug in players._ITEM_NAMES_RU else \
                    (players._block_label(bslug) if bslug else "")
                ground = c["slot"] == "ground_inv"
                merged = collections.OrderedDict()      # одинаковые стопки в одном хранилище — одной строкой
                for it in c["items"]:
                    merged[it["type"]] = merged.get(it["type"], 0) + it["count"]
                rows.append({"x": c["x"], "y": c["y"], "ground": ground, "block": "" if ground else (bslug or ""),
                             "what": "на земле" if ground else (what or "хранилище"),
                             "items": [{"id": items.get(t) or "", "name": players.item_label(items.get(t)) or "#%s" % t, "count": n}
                                       for t, n in merged.items()],
                             "total": c["total"]})
            rows.sort(key=lambda r: (r["ground"], -r["total"]))
            out.append({"map": mp, "name": names.get(mp) or "карта %s" % mp, "territories": len(blk),
                        "containers": rows, **(station or {})})
        return out

    # ------------------------------------------------------------ карта своих участков
    def _my_map_ids(self, uid):
        wd = players.find_world_dir(self.cfg)
        raw = players._read_json(players._user_file(wd, uid)) if wd else {}
        ids = [t.get("mapId") for t in raw.get("userTerritories") or []]
        if raw.get("mapId") is not None:
            ids.append(raw.get("mapId"))
        with self._elock:   # и карты, где бывал раньше
            ids += [int(k) for k, v in (self._explored.get(str(uid)) or {}).items() if v]
        return wd, raw, [m for m in dict.fromkeys(ids) if m not in (None, 0)]

    def _api_my_maps(self, uid, q):
        wd, raw, ids = self._my_map_ids(uid)
        names = self._map_names()
        out = []
        for mp in ids:
            dim = players.map_dim(wd, mp)
            if not dim:
                continue
            out.append({"map": mp, "name": names.get(mp) or "карта %s" % mp, "w": dim["w"], "h": dim["h"],
                        "here": mp == raw.get("mapId"),
                        "territories": [{"x": (t.get("pos") or {}).get("x"), "y": (t.get("pos") or {}).get("y")}
                                        for t in raw.get("userTerritories") or [] if t.get("mapId") == mp]})
        out.sort(key=lambda x: -len(x["territories"]))
        return {"ok": True, "maps": out, "me": self._my_pos(wd, raw), "fog_radius": FOG_RADIUS}

    @staticmethod
    def _fog(w, h, pixels, rects, r):
        """Туман войны: всё закрашено FOG_RGB, кроме «скруглённых» прямоугольников
        ``rects`` (x0, y0, x1, y1 — игровые клетки), расширенных на ``r`` клеток.
        Строки картинки идут сверху, игровой y = h-1-строка."""
        out = bytearray(bytes(FOG_RGB) * (w * h))
        for x0, y0, x1, y1 in rects:
            for gy in range(max(0, int(y0 - r)), min(h - 1, int(y1 + r)) + 1):
                dy = 0 if y0 <= gy <= y1 else min(abs(gy - y0), abs(gy - y1))
                if dy > r:
                    continue
                half = int((r * r - dy * dy) ** 0.5)
                a, b = max(0, int(x0) - half), min(w - 1, int(x1) + half)
                if a > b:
                    continue
                row = (h - 1 - gy) * w * 3
                out[row + a * 3:row + (b + 1) * 3] = pixels[row + a * 3:row + (b + 1) * 3]
        return bytes(out)

    def _api_my_map_ready(self, uid, q):
        """Подготовить картинку карты (с ходом расчёта через задачу) — PNG потом отдаётся из кэша сразу."""
        try:
            mp = int((q.get("map") or [""])[0])
        except ValueError:
            return {"ok": False, "error": "bad map"}
        wd, raw, ids = self._my_map_ids(uid)
        if mp not in ids:
            return {"ok": False, "error": "нет доступа к этой карте"}
        self._map_seen[mp] = time.time()
        m = self._map_get(mp)
        return {"ok": True} if m.get("ok") else {"ok": False, "error": m.get("error") or "карта не нарисовалась"}

    def _api_my_map_image(self, uid, q):
        """PNG карты с туманом войны: видно только FOG_RADIUS клеток вокруг
        персонажа и вокруг своих участков — туман накладывается ЗДЕСЬ, целая карта
        наружу не уходит. Сырые пиксели кэшируются на всех (отрисовка — десятки
        секунд). Отдаём только карты, где у игрока есть участки или где он сейчас."""
        try:
            mp = int((q.get("map") or [""])[0])
        except ValueError:
            return {"ok": False, "error": "bad map"}
        wd, raw, ids = self._my_map_ids(uid)
        if mp not in ids:
            return {"ok": False, "error": "нет доступа к этой карте"}
        self._map_seen[mp] = time.time()
        m = self._map_get(mp)
        if not m.get("ok"):
            return m
        rects = [(t["x"] * 8, t["y"] * 8, t["x"] * 8 + 7, t["y"] * 8 + 7)
                 for t in ((tt.get("pos") or {}) for tt in raw.get("userTerritories") or [] if tt.get("mapId") == mp)
                 if t.get("x") is not None and t.get("y") is not None]
        me = self._my_pos(wd, raw)
        if me.get("map") == mp and me.get("x") is not None:
            rects.append((me["x"], me["y"], me["x"], me["y"]))
        with self._elock:   # где бывал раньше — тоже открыто (центр блока 8×8)
            rects += [(bx * 8 + 4, by * 8 + 4, bx * 8 + 4, by * 8 + 4)
                      for bx, by in (self._explored.get(str(uid)) or {}).get(str(mp)) or []]
        return players.mapdt._png_bytes(m["w"], m["h"], self._fog(m["w"], m["h"], m["pixels"], rects, FOG_RADIUS), 1)

    def _map_refresh(self, mp):
        """Перерисовать карту (десятки секунд) — не больше одной перерисовки на карту."""
        with self._map_lock:
            if mp in self._map_busy:
                return None
            self._map_busy.add(mp)
            self._busy_t[mp] = time.time()
        try:
            wd = players.find_world_dir(self.cfg)
            mt = self._map_file_mt(wd, mp) if wd else None     # до разбора: сохранение во время него — пересчёт позже
            nm = self._mname(mp)
            d = self._timed("pix:%d" % mp, "Рисую карту «%s»" % nm, "Drawing map «%s»" % nm,
                            lambda: players.map_pixels(self.cfg, mp))
            if d.get("ok"):
                ts = time.time()
                self._map_img[mp] = (ts, d)
                self._file_mt[("pix", mp)] = mt
                self._disk_map_save("pix", mp, mt, ts, d)
            return d
        except Exception:  # noqa: BLE001
            logging.exception("playerweb: карта %s", mp)
            return None
        finally:
            with self._map_lock:
                self._map_busy.discard(mp)

    def _map_get(self, mp):
        """Кэш со «старым, пока обновляется»: устаревшая картинка отдаётся сразу,
        перерисовка идёт в фоне; ждать приходится только самый первый раз."""
        if mp not in self._map_img:
            self._disk_map_get("pix", mp)
        hit = self._map_img.get(mp)
        if hit:
            wd = players.find_world_dir(self.cfg)
            if wd and mp not in self._map_busy and self._stale("pix", wd, mp):
                threading.Thread(target=self._map_refresh, args=(mp,), daemon=True).start()
            return hit[1]
        if mp in self._map_busy:     # кто-то уже рисует её — дождаться
            nm = self._mname(mp)
            self._busy_wait(mp, "pix:%d" % mp, "Карта «%s» уже рисуется" % nm, "Map «%s» is being drawn" % nm, 120)
        hit = self._map_img.get(mp)
        if hit:
            return hit[1]
        return self._map_refresh(mp) or {"ok": False, "error": "карта не нарисовалась"}

    @staticmethod
    def _my_pos(wd, raw):
        pos = ((players._read_json(os.path.join(wd, "Data", "units", "unit%s.json" % raw["unitId"])) or {}).get("pos")
               if raw.get("unitId") is not None else None) or {}
        return {"map": raw.get("mapId"), "x": pos.get("x"), "y": pos.get("y")}

    def _my_clan_id(self, uid):
        wd = players.find_world_dir(self.cfg)
        raw = players._read_json(players._user_file(wd, uid)) if wd else {}
        return raw.get("clanId") or 0

    def _api_clan(self, uid, q):
        cid = self._my_clan_id(uid)
        if not cid:
            return {"ok": True, "none": True}
        d = players.clan_detail(self.cfg, cid)
        if d.get("ok"):
            # техи/исследования/часы участников — их личное, в панель игрока не отдаём
            d.pop("coverage", None)
            d["members"] = [{k: m.get(k) for k in ("id", "name", "role", "role_name", "rating", "clan_point",
                                                   "online", "level", "last_seen_h", "spec")}
                            for m in d.get("members") or []]
            d["history"] = players.clan_history(self.cfg, cid, self._ct_events, self._ct_points, 30)
        return d

    def _server_refresh(self):
        """Пересобрать сводку (фон, раз в SERVER_SUMMARY_SEC). Неудача — остаётся прежняя."""
        d = self._server_build()
        if d.get("ok"):
            d["updated"] = int(time.time())
            self._srv_sum = {"t": time.time(), "ru": d, "en": _tr(d)}
        return self._srv_sum or {"ru": d, "en": d}

    def _server_summary(self, lang):
        """Сводка для главной и «Сервера»: одна на всех игроков, запросы её не пересчитывают
        (только самый первый после запуска панели, пока фон её ещё не собрал)."""
        s = self._srv_sum
        if not s:
            with self._srv_lock:
                s = self._srv_sum or self._server_refresh()
        return s["en" if lang == "en" else "ru"]

    def _server_build(self):
        snap = self.state.data.get("last_snapshot") or {}
        wd = players.find_world_dir(self.cfg)
        online = []
        if wd:
            names = players.load_user_list(wd)
            clans = players.load_clans(wd)
            for u, on in players._online_now(wd).items():
                if not on:
                    continue
                raw = players._read_json(players._user_file(wd, u)) or {}
                c = clans.get(raw.get("clanId") or 0)
                online.append({"name": names.get(u) or raw.get("name") or ("id %s" % u),
                               "level": raw.get("unitLevel"), "clan": c["name"] if c else ""})
            online.sort(key=lambda x: (-(x["level"] or 0), x["name"].lower()))
        lb = self._cached("leaders", LEADERS_CACHE_SEC,
                          lambda: players.leaderboards(self.cfg, self._tt_log, self._ct_points))
        ser = self._cached("online24", 120, lambda: players.online_series_recent(self.cfg, 24))
        rt = self._cached("rating", LEADERS_CACHE_SEC, lambda: players.rating_top(self.cfg, 10))
        # «id N» — аккаунта уже нет в user_list (удалён) — игрокам такие строки ни к чему
        strip = lambda rows: [{"name": r.get("name"), "v": r.get("v")} for r in rows or []
                              if not str(r.get("name") or "").startswith("id ")]
        return {
            "ok": True,
            "game_up": bool((snap.get("game") or {}).get("running")),
            "snapshot_age": int(time.time() - snap["ts"]) if snap.get("ts") else None,
            "online": online,
            "online_series": [{"t": p["t"], "v": p["n"]} for p in ser.get("series") or []],
            "online_peak": ser.get("peak"),
            "rating": [{"name": r["name"], "reward": r["reward"]} for r in rt.get("top") or []],
            "traders": strip(lb.get("traders")),
            "clans": [{"name": c.get("name"), "rating": c.get("rating"), "growth": c.get("growth")}
                      for c in lb.get("clans") or []],
        }


PAGE = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="icon" href="/favicon.ico">
<style>
:root{--bg:#0f1216;--panel:#171c22;--panel2:#1e252d;--line:#2b333d;--fg:#e7ecf1;--mut:#93a1b0;
  --acc:#4c8dff;--ok:#3fb950;--warn:#d29922;--err:#f85149;--s1:#3987e5;--s2:#d95926}
@media (prefers-color-scheme: light){:root{--bg:#f4f6f8;--panel:#fff;--panel2:#eef1f4;--line:#d7dde3;
  --fg:#1b2229;--mut:#5b6670;--acc:#1f6feb;--ok:#1a7f37;--warn:#9a6700;--err:#cf222e;--s1:#2a78d6;--s2:#eb6834}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:10px 16px;background:var(--panel);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5;flex-wrap:wrap}
header h1{font-size:16px;margin:0;display:flex;align-items:center;gap:8px}
#logo{width:28px;height:28px;border-radius:6px;object-fit:contain}
header .sp{flex:1}
a.play{display:inline-flex;align-items:center;gap:6px;padding:5px 12px;border-radius:6px;background:#1b2838;color:#fff;text-decoration:none;font-weight:600;border:1px solid #2a475e}
a.play:hover{background:#2a475e}
nav{display:flex;gap:4px;flex-wrap:wrap;padding:8px 16px;border-bottom:1px solid var(--line)}
nav button.on{background:var(--acc);border-color:var(--acc);color:#fff}
main{padding:16px;max-width:1200px;margin:0 auto}
button,input,select{font:inherit;color:var(--fg);background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:7px 12px}
button{cursor:pointer} button:hover{border-color:var(--acc)}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:12px}
.card h3{margin:0 0 10px;font-size:15px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.kv{display:grid;grid-template-columns:auto 1fr;gap:4px 14px}
.kv div:nth-child(odd){color:var(--mut)}
.muted{color:var(--mut)} .small{font-size:12px}
.msg{padding:8px 12px;border-radius:8px;border:1px solid var(--line)} .msg.err{border-color:var(--err);color:var(--err)}
table{border-collapse:collapse;width:100%} th,td{text-align:left;padding:5px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:500;font-size:12px}
.chips{display:flex;flex-wrap:wrap;gap:5px} .chip{border:1px solid var(--line);border-radius:12px;padding:1px 9px;font-size:12px}
tr.got td{opacity:.45} tr.got td,tr.got td *{text-decoration:line-through}
.pill{border-radius:10px;padding:1px 8px;font-size:12px;border:1px solid var(--line)}
.pill.ok{color:var(--ok);border-color:var(--ok)} .pill.warn{color:var(--warn);border-color:var(--warn)} .pill.err{color:var(--err);border-color:var(--err)}
.bar{height:6px;background:var(--panel2);border-radius:3px;overflow:hidden} .bar>i{display:block;height:100%;background:var(--acc)}
.login{max-width:340px;margin:60px auto} .login input{width:100%;margin-bottom:10px}
.landing{display:grid;grid-template-columns:minmax(0,1fr) 320px;gap:12px;align-items:start}
.landing .login{margin:0;max-width:none} .landing-side{position:sticky;top:70px}
.landing .grid{grid-template-columns:repeat(auto-fit,minmax(240px,1fr))}
@media (max-width:860px){.landing{grid-template-columns:1fr} .landing-side{position:static;order:-1}}
.scroll{max-height:420px;overflow:auto}
/* карточка-колонка: .grow забирает всю оставшуюся высоту (ряд грида тянет карточки до самой высокой) */
.card.fill{display:flex;flex-direction:column}
.card.fill>.grow{flex:1 1 0;min-height:80px;max-height:none;overflow:auto;align-content:flex-start}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.chatlog{height:62vh;overflow:auto;display:flex;flex-direction:column;gap:6px;padding:6px;border:1px solid var(--line);border-radius:8px;background:var(--bg)}
.cmsg{max-width:80%;align-self:flex-start;background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:5px 10px}
.cmsg.out{align-self:flex-end;border-color:var(--acc)}
.cmeta{font-size:12px} .ctext{white-space:pre-wrap;word-break:break-word}
.conv{display:grid;grid-template-columns:260px 1fr;gap:10px}
.convlist{max-height:66vh;overflow:auto;border:1px solid var(--line);border-radius:8px}
.conv-it{padding:8px 10px;border-bottom:1px solid var(--line);cursor:pointer} .conv-it:hover,.conv-it.on{background:var(--panel2)}
.ell{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.backbtn{display:none}
@media (max-width:700px){.conv{grid-template-columns:1fr} .conv.open .convlist{display:none} .conv:not(.open) .convpane{display:none} .backbtn{display:inline-block}}
.ico{display:inline-block;flex:0 0 auto;background-repeat:no-repeat;vertical-align:middle}
.iname{display:inline-flex;align-items:center;gap:6px}
.ibtn{display:inline-flex;align-items:center;gap:6px;padding:3px 10px 3px 5px;border:1px solid var(--line);border-radius:14px;background:var(--panel2);color:var(--fg);cursor:pointer;font:inherit;line-height:1.3}
.ibtn:hover{border-color:var(--acc)} .ibtn .n{color:var(--mut);font-size:12px}
.ibtns{display:flex;flex-wrap:wrap;gap:6px}
@media (max-width:600px){main{padding:10px}
  nav{flex-wrap:nowrap;overflow-x:auto;padding:6px 10px;scrollbar-width:none} nav::-webkit-scrollbar{display:none}
  nav button{flex:0 0 auto} header{padding:8px 10px;gap:6px} header h1{font-size:15px} #who .nk{display:none}}
/* загрузка: этап, полоса хода, сколько прошло/осталось; заглушки строк под ней */
.ld{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:12px}
.ld-st{font-weight:500}
.ld .bar{margin:10px 0 6px} .ld .bar>i{transition:width .9s linear}
.bar.ind>i{width:30%;animation:ind 1.4s ease-in-out infinite}
@keyframes ind{0%{margin-left:-30%}100%{margin-left:100%}}
.spin{width:14px;height:14px;border:2px solid var(--line);border-top-color:var(--acc);border-radius:50%;animation:spin .8s linear infinite;flex:0 0 auto}
@keyframes spin{to{transform:rotate(360deg)}}
.sk{height:10px;border-radius:5px;background:var(--panel2);margin-top:9px;animation:skp 1.5s ease-in-out infinite}
@keyframes skp{50%{opacity:.45}}
.stale{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px;padding:6px 10px;border:1px dashed var(--line);border-radius:8px;color:var(--mut)}
.stale.fresh{border-style:solid;border-color:var(--acc);color:var(--fg)}
.stale button{padding:3px 10px}
#busy{display:none;align-items:center;gap:6px;max-width:320px}
@media (prefers-reduced-motion:reduce){.spin,.bar.ind>i,.sk{animation:none}}
</style>
</head>
<body>
<header><h1 id="ttl"><img id="logo" src="/favicon.ico?v=__FAVV__" alt="" onerror="this.remove()">__TITLE__</h1><span class="sp"></span><a id="playbtn" class="play" href="https://store.steampowered.com/app/__APPID__/" target="_blank" rel="noopener"><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="M11.98 0C5.67 0 .5 4.87.02 11.05l6.44 2.66a3.4 3.4 0 0 1 1.92-.59l.19.01 2.86-4.15v-.06a4.53 4.53 0 1 1 4.53 4.53h-.1l-4.08 2.91.01.16a3.4 3.4 0 0 1-6.73.68L.44 15.3A12 12 0 1 0 11.98 0zM7.54 18.21l-1.47-.61a2.55 2.55 0 1 0 1.4-3.5l1.52.63a1.88 1.88 0 0 1-1.45 3.48zm11.42-9.3a3.02 3.02 0 1 0-6.04 0 3.02 3.02 0 0 0 6.04 0zm-5.28 0a2.27 2.27 0 1 1 4.54 0 2.27 2.27 0 0 1-4.54 0z"/></svg><span id="playtxt">Играть</span></a><span id="who" class="muted"></span><button id="admbtn" type="button" style="display:none"></button><button id="lang" type="button" title="Русский / English"></button></header>
<nav id="nav" style="display:none"></nav>
<main id="main"></main>
<script>
// ---- язык: RU по умолчанию для ru/uk/be браузеров, иначе EN; строки интерфейса
// обёрнуты в L("русский текст") -> английский из словаря ниже
var LANG=(function(){ try{ var v=localStorage.getItem("swp_lang"); if(v==="ru"||v==="en") return v; }catch(e){}
  return /^(ru|uk|be)/i.test(navigator.language||"")? "ru" : "en"; })();
var LOC=LANG==="en"? "en" : "ru";
var EN_DICT={
  "кораблей: ":"ships: ",
  "звёздные системы":"star systems",
  "мои системы (клик — к схеме)":"my systems (click — to the chart)",
  "Галактика":"Galaxy",
  "На планетах":"On planets","В космосе":"In space","На планетах у вас нет ракет, машин и другого транспорта.":"You have no rockets, cars or other vehicles on planets.",
  "на земле: ":"landed: ",
  "Координаты":"Coordinates",
  "приблизить":"zoom in",
  "отдалить":"zoom out",
  "сбросить":"reset",
  "колёсико — масштаб, мышью — двигать, двойной клик — сброс":"wheel — zoom, drag — pan, double-click — reset",
  "Транспорт":"Transport",
  "Вы сейчас в транспорте: ":"You are in a vehicle now: ",
  "Космос":"Space",
  "в полёте":"in flight",
  "стоит рядом: ":"parked near: ",
  "в открытом космосе":"in open space",
  "Ракеты и корабли":"Rockets and ships",
  "У вас нет ракет в космосе.":"You have no rockets in space.",
  "Состояние":"Status",
  "Где":"Where",
  "Прочность":"Hull",
  "На борту":"Aboard",
  "Трюм":"Hold",
  "космос":"space",
  "Показать на карте космоса":"Show on the space map",
  "Наземный и водный транспорт":"Ground and water vehicles",
  "Список появится через пару минут — идёт сбор данных по картам.":"The list appears in a couple of minutes — map data is being collected.",
  "Нет машин, лодок, танков и амфибий на картах.":"No cars, boats, tanks or amphibians on the maps.",
  "Энергия":"Energy",
  "Звёздная система ":"Star system ","система ":"system ",
  "в пути":"travelling",
  "в движении":"moving","в пути, далеко от звезды":"travelling, far from the star","В этой системе у вас нет участков — только корабли.":"You have no plots in this system — only ships.",
  "У вас пока нет участков на планетах и кораблей в космосе.":"You have no plots on planets and no ships in space yet.","Космос: мои планеты и корабли":"Space: my planets and ships",
  "планеты":"of planet",
  "Космос":"Space","У вас пока нет участков на планетах.":"You have no plots on planets yet.",
  "Планеты и спутники, на которых у вас есть участки, и ваши корабли рядом. Звезда — в центре, пунктир — орбита.":"Planets and moons where you have plots, and your ships nearby. The star is in the centre, dashed lines are orbits.",
  "Звезда":"Star",
  "звезда":"star",
  "мои планеты (число — участков)":"my planets (number = plots)",
  "мои корабли":"my ships",
  "Объект":"Object",
  "Тип":"Type",
  "Участков":"Plots",
  "От звезды":"From star",
  "Звёздная система #":"Star system #",
  "Ещё кораблей в пути вдали от звезды: ":"More ships travelling far from the star: ",
  "Участки в других системах (без схемы): ":"Plots in other systems (no chart): ",
  "карта ":"map ",
  "Мои планеты в космосе":"My planets in space",
  "планета":"planet",
  "спутник":"moon",
  "астероид":"asteroid",
  "участков: ":"plots: ",
  "Просмотр глазами игрока ":"Viewing as player ","только чтение":"read-only","Выйти из просмотра":"Exit view",
  "Журнал":"Journal",
  "Где лежит?":"Where is it?",
  "Корабли":"Ships",
  "Что ищем? Например: уголь":"What are you looking for? E.g.: coal",
  "Поиск по инвентарю, складу, сундукам на участках и станциях, торговым складам и трюмам. Пусто — показать всё.":"Search your inventory and storage, plot and station chests, trade storage, and ship holds. Leave blank to show everything.",
  "С собой":"Carried",
  "Склад персонажа":"Character storage",
  "Склад торгового терминала":"Trade terminal storage",
  "Не нашлось ни в одном вашем хранилище.":"Not found in any of your storages.",
  "Пока ничего нет.":"Nothing yet.",
  "Итого":"Total",
  "Где именно":"Where exactly",
  "Где":"Where",
  "Что":"What",
  "Склад терминала появится через пару минут — идёт сбор данных рынка.":"Terminal storage will appear in a couple of minutes — market data is being collected.",
  "Мои корабли":"My ships",
  "У вас нет кораблей в космосе.":"You have no ships in space.",
  "рядом: ":"near: ",
  " ед.":" u.",
  "в пути, вдали от объектов системы":"travelling, far from system objects",
  "Координаты":"Coordinates",
  "система #":"system #",
  "Движется":"Moving",
  "да":"yes",
  "нет":"no",
  "скорость ":"speed ",
  "Прочность":"Hull",
  "На борту":"Aboard",
  "Трюм":"Hold",
  "пусто":"empty",
  "Мои станции":"My stations",
  "Название":"Name",
  "Система":"System",
  "Размер":"Size",
  "Позиции — на момент последнего сохранения мира сервером.":"Positions are as of the server's last world save.",
  "Техи":"Techs",
  "Исследование":"Research",
  "Ускорители":"Boosters",
  "Уровни":"Levels",
  "Смерти":"Deaths",
  "Награды":"Rewards",
  "Роли":"Roles",
  "Участки":"Plots",
  "Сессии":"Sessions",
  "Нет событий":"No events",
  "Когда":"When",
  "Событие":"Event",
  " мин":" min",
  "Мой журнал":"My journal",
  "Ваши события из журналов сервера: изученные техи, ускорители, уровни, клан, смерти, награды, игровые сессии. Нажмите на категорию, чтобы скрыть или показать её.":"Your events from the server logs: techs learned, boosters, levels, clan, deaths, rewards, play sessions. Click a category to hide or show it.",
  "Изучено":"Learned",
  "Потрачено ускорителей":"Boosters spent",
  "Получено ускорителей":"Boosters received",
  "Вступил в клан":"Joined clan",
  "Покинул клан":"Left clan",
  "Новая роль в клане":"New clan role",
  "Клан изучил":"Clan researched",
  "Новый уровень":"New level",
  "Гибель":"Killed",
  "Сброс позиции":"Position reset",
  "Смерть от голода":"Died of hunger",
  "Смерть от удушья":"Suffocated",
  "Смерть от газа":"Killed by gas",
  "Смерть от мха":"Killed by moss",
  "Смерть":"Death",
  "Награда сезонного рейтинга":"Season rating reward",
  "Выдана роль в игре":"In-game role granted",
  "Снесён участок":"Plot removed",
  "Доступ":"Access", "поделились: ":"shared by: ", "от ":"from ", "поделились другие игроки":"shared by other players",
  "поделились объектами: ":"objects shared: ", "только я":"only me", "всем":"everyone", "друзьям":"friends", "игрокам: ":"players: ",
  "Ники через запятую или с новой строки":"Nicknames separated by commas or new lines", "Только я":"Only me",
  "Друзьям (список друзей в игре)":"Friends (in-game friends list)", "Всем игрокам":"All players", "Выбранным игрокам":"Selected players",
  "Поделиться: ":"Share: ", "Кому показать эту планету на карте космоса (название и координаты). Они смогут писать в её комментарии.":"Who should see this planet on the space map (name and coordinates). They will be able to post in its comments.",
  "Сохранить":"Save", "Комментарии к планете":"Planet comments", "Отправить":"Send",
  "Сообщение… (Enter — отправить, Shift+Enter — новая строка)":"Message… (Enter — send, Shift+Enter — new line)",
  "Комментариев пока нет — напишите первым.":"No comments yet — be the first.",
  "Видят все, кому видна эта планета: у кого там участки, кто там бывал и с кем ею поделились.":"Visible to everyone who can see this planet: players with plots there, who have been there, or with whom it was shared.",
  "делиться можно только своими планетами":"you can only share your own planets", "это не планета":"this is not a planet",
  "нет таких игроков":"no such players", "укажите игроков":"specify players", "пустое сообщение":"empty message",
  "нет доступа к этой планете":"no access to this planet", "слишком часто":"too often", "только просмотр":"view only",
  "Планеты, спутники и астероиды, где у вас есть участки или куда вы садились, которыми с вами поделились, и ваши корабли. Звезда — в центре. Корабли далеко от звезды — стрелкой на краю схемы. «Доступ» — поделиться планетой с друзьями, всеми или выбранными игроками; 💬 — комментарии к планете.":"Planets, satellites and asteroids where you have plots, have landed or that were shared with you, and your ships. The star is in the centre; ships far from it are an arrow at the edge. “Access” — share a planet with friends, everyone or selected players; 💬 — planet comments.",
  "Посадка":"Landing", "Первая посадка":"First landing", "Взлёт в космос":"Takeoff to space",
  "Перелёт":"Transfer", "Перелёт (впервые)":"Transfer (first time)", "Посадки":"Landings",
  "бывали":"visited", "вы здесь бывали, участков нет":"you have been here, no plots",
  "где бывали (без участков)":"visited (no plots)", "посещено объектов: ":"objects visited: ",
  "Вы пока не садились на планеты, у вас нет участков и кораблей в космосе.":"You have not landed on any planets yet and have no plots or ships in space.",
  "Планеты, спутники и астероиды, где у вас есть участки или куда вы садились, и ваши корабли. Звезда — в центре. Корабли далеко от звезды — стрелкой на краю схемы.":"Planets, satellites and asteroids where you have plots or have landed, and your ships. The star is in the centre. Ships far from the star are shown as an arrow at the edge.",
  "В этой системе вы не садились и участков нет — только корабли.":"You have not landed in this system and have no plots here — only ships.",
  "Карта открывается по мере того, как вы садитесь на планеты и ставите участки: здесь только системы, где вы бывали или где у вас есть участки.":"The map opens up as you land on planets and claim plots: only systems you have visited or have plots in are shown.",
  "Регистрация на сервере":"Registered on the server",
  "Игровая сессия":"Play session",
  "Сейчас в игре":"In game now",
  "Место":"Place",
  "в этом сезоне у вас пока нет очков":"no points this season yet",
  " из ":" of ",
  "Очки сезона":"Season points",
  "Награда за это место":"Reward for this place",
  " ускор.":" boosters",
  "нет · награды получают места 1–":"none · rewards go to places 1–",
  "До места ":"To place ",
  " очков":" points",
  "До призового места ":"To prize place ",
  "Отрыв от места ":"Lead over place ",
  "Последняя раздача наград":"Last reward payout",
  "Мои награды":"My rewards",
  "Сезонный рейтинг — моё место":"Season rating — my place",
  "Цены записываются раз в час — история появится, когда накопятся снимки рынка.":"Prices are recorded hourly — history appears once market snapshots accumulate.",
  "— выберите предмет —":"— pick an item —",
  "Цена за 1 шт. по предложениям на рынке, снимок раз в час. Снимков: ":"Price per 1 item from market offers, hourly snapshot. Snapshots: ",
  " · с ":" · since ",
  "Средняя (медианная) цена, ":"Median price, ",
  "Самая низкая цена, ":"Lowest price, ",
  "время":"time",
  "Лотов на рынке":"Lots on the market",
  "лотов":"lots",
  "Также продают за: ":"Also sold for: ",
  "История цен":"Price history",
  "Ник и пароль — те же, что при входе на сервер. После входа — профиль, исследования, карта, сундуки, рынок, чат и клан.":"Same nickname and password you use to join the server. After logging in: profile, research, map, chests, market, chat and clan.",
  "Английский":"English",
  "сообщений: ":"messages: ",
  "это начало переписки":"this is the beginning",
  "прокрутите вверх — загружу ещё":"scroll up to load more",
  "вы: ":"you: ",
  "Выберите собеседника слева.":"Pick a conversation on the left.",
  "Только чтение. Прокрутите вверх, чтобы загрузить более старые сообщения; новые подгружаются раз в 20 секунд.":"Read-only. Scroll up to load older messages; new ones arrive every 20 seconds.",
  "Админка":"Admin", "Играть":"Play",
  "Новый админский пароль (от 8 символов)":"New admin password (8+ chars)",
  "Админский пароль":"Admin password",
  "Повторите пароль":"Repeat password",
  "Пароли не совпадают":"Passwords do not match",
  "Неверный админский пароль":"Wrong admin password",
  "Пароль: не короче 8 символов, не игровой и не ник":"Password: 8+ chars, not your game password and not your nickname",
  "Админ-панель":"Admin panel",
  "Задайте отдельный админский пароль — не такой, как в игре. Он понадобится при каждом входе в админку.":"Set a separate admin password — different from your game one. You will need it every time you enter the admin panel.",
  "Введите ваш админский пароль (не игровой).":"Enter your admin password (not the game one).",
  "Отмена":"Cancel",
  "Сундуки":"Chests",
  "Личная станция":"Personal station",
  "Клановая станция":"Clan station",
  "Нет участков или доступных станций.":"No plots or accessible stations.",
  "Мои сундуки":"My chests",
  "Найти предмет в сундуках":"Find an item in chests",
  "Где (X, Y)":"Where (X, Y)",
  "Лежит":"Contents",
  "участков: ":"territories: ",
  "хранилищ: ":"storages: ",
  "Всего в хранилищах":"Total in storage",
  "Хранилища и предметы на земле на ваших участках, личных и клановых станциях.":"Storage and dropped items on your plots, personal stations, and clan stations.",
  "Неверный ник или пароль":"Wrong nickname or password",
  "Слишком много попыток, подождите":"Too many attempts, please wait",
  "Сессия истекла":"Session expired",
  "Ошибка сервера":"Server error",
  "Нет связи с сервером":"No connection to the server",
  "Загрузка…":"Loading…",
  "Считаю…":"Calculating…"," мин ":" min "," из ":" of ","прошло ":"elapsed "," · осталось ~":" · about ",
  " · оценки времени пока нет — считаю впервые":" · no time estimate yet — first calculation",
  " · дольше обычного, почти готово…":" · longer than usual, almost done…",
  "Сервер сейчас обновляет данные карт (":"The server is updating map data (",") — поэтому дольше обычного":") — so it takes longer than usual",
  " ч назад":" h ago","Данные от ":"Data from "," — свежие уже считаются":" — fresh data is being calculated",
  "Свежие данные готовы":"Fresh data is ready","Показать":"Show",
  "Собираю предложения со всех карт — страница обновится сама":"Collecting offers from all maps — the page will update itself",
  " ч ":" h ",
  " мин":" min",
  "Ник в игре":"In-game nickname",
  "Пароль из игры":"In-game password",
  " с)":" s)",
  "Вход для игроков":"Player login",
  "Запомнить меня на 30 дней":"Remember me for 30 days",
  "Войти":"Log in",
  "Профиль":"Profile",
  "История":"History",
  "Изучение":"Research",
  "Крафт":"Craft",
  "Справочник":"Handbook",
  "Рынок":"Market",
  "Карта":"Map",
  "Клан":"Clan",
  "Чат":"Chat",
  "Сервер":"Server",
  "Выйти":"Log out",
  "Энергия":"Energy",
  "Сытость":"Satiety",
  "Здоровье":"Health",
  "Меткость":"Accuracy",
  "Скорость движения":"Movement speed",
  "Скорость действия":"Action speed",
  "Скорость атаки":"Attack speed",
  "Генетика A":"Genetics A",
  "Генетика B":"Genetics B",
  "Генетика C":"Genetics C",
  "Генетика D":"Genetics D",
  "Кислород":"Oxygen",
  "Очки генетики":"Genetic points",
  "Опыт":"Experience",
  "Уровень":"Level",
  "Очки распределения":"Distribution points",
  "пусто":"empty",
  "Предмет":"Item",
  "Кол-во":"Qty",
  "Прочность":"Durability",
  "Статус":"Status",
  "в игре":"in game",
  "не в игре":"offline",
  "Лидер":"Leader",
  "Офицер":"Officer",
  "Участник":"Member",
  "Капрал":"Corporal",
  "Очки клана":"Clan points",
  "Рейтинг":"Rating",
  "Наиграно":"Played",
  " ч":" h",
  "Сессий":"Sessions",
  " · в среднем ":" · avg ",
  "Первый вход":"First seen",
  "Бан":"Ban",
  "ещё ":"",
  "да":"yes",
  "Исследования":"Research",
  "Сейчас изучается":"Researching now",
  " · осталось ":" · left ",
  "ничего":"nothing",
  "Изучено технологий":"Technologies researched",
  "Вложено времени":"Time invested",
  "Ускорители":"Boosters",
  "Аватар":"Avatar",
  "Способности":"Abilities",
  "нет":"none",
  "нет территорий":"no territories",
  "Где я":"Where I am",
  "Координаты":"Coordinates",
  "Точка возрождения":"Respawn point",
  "Мои территории":"My territories",
  "Склад":"Storage",
  "С собой":"Carrying",
  "Друзья (":"Friends (",
  "Игрок":"Player",
  "Последние смерти":"Recent deaths",
  "Когда":"When",
  "Что":"What",
  "Награды за рейтинг":"Rating rewards",
  "Награда":"Reward",
  "изучено":"researched",
  "изучается":"researching",
  "доступно":"available",
  "закрыто":"locked",
  "\nВремя: ":"\nTime: ",
  "\nОткрывает: ":"\nUnlocks: ",
  "Нажмите на технологию — покажу путь до неё и сколько осталось.":"Click a technology to see the path to it and how much is left.",
  "Изучено ":"Researched ",
  " · доступно сейчас ":" · available now ",
  " · закрыто ":" · locked ",
  "Осталось: ":"Left: ",
  " шаг(ов) · ~":" step(s) · ~",
  "Открывает: ":"Unlocks: ",
  "Сейчас":"Now",
  "Изучается":"Researching",
  "Осталось":"Left",
  "Схема изучения":"Research tree",
  "Что скрафтить?":"What to craft?",
  "Время крафта: ":"Craft time: ",
  " с":" s",
  " · нужно: ":" · needs: ",
  "Сырьё":"Raw materials",
  "Ресурс":"Resource",
  "Нужно":"Needed",
  "Промежуточное":"Intermediate",
  "Крафтов":"Crafts",
  "Технологии":"Technologies",
  "Технология":"Technology",
  "У меня":"Mine",
  "нет · ещё ":"no · ",
  " шаг(ов), ~":" more step(s), ~",
  "Раскладка до сырья":"Raw material breakdown",
  "Посчитать":"Calculate",
  "Калькулятор крафта":"Craft calculator",
  "Пересчитать":"Recalculate",
  "Пересчитать данные этой вкладки":"Recalculate this tab's data",
  "Считаю…":"Calculating…"," мин ":" min ",
  "Карты пересчитываются в фоне — обновите вкладку через минуту":"Maps are being recalculated in the background — reopen the tab in a minute",
  "Можно раз в 30 с, ещё ":"Once per 30 s, wait ",
  "+ Добавить":"+ Add",
  "Убрать":"Remove",
  "Нет рецепта: ":"No recipe: ",
  "Есть":"Got",
  "Отметить: уже есть":"Mark as collected",
  "Снять отметки":"Clear marks",
  "1. Ресурсы по рецепту":"1. Recipe resources",
  "Что уходит прямо в рецепты этого списка.":"What goes directly into the recipes of this list.",
  "2. Базовые ресурсы":"2. Base resources",
  "Всё разложено до сырья, которое добывается или находится в мире.":"Everything broken down to raw materials that are mined or found in the world.",
  "3. Время":"3. Time",
  "Ручной крафт: ":"Hand crafting: ",
  " (при скорости действия 1; клановый бонус — вдвое быстрее)":" (at action speed 1; clan bonus makes it twice as fast)",
  "Верстак":"Workbench",
  "Что делаем":"What we make",
  "Порций":"Batches",
  "Топливо":"Fuel",
  "что перерабатываем":"what we process",
  "Загрузить":"Load",
  "Получим":"Get",
  "Станок делает 1 порцию за ":"A machine makes 1 batch per ",
  " с и берёт не больше 1 топлива за это время. В скобках — энергия топлива.":" s and takes at most 1 fuel item in that time. Fuel energy is in brackets.",
  "Сколько станков":"Machines",
  "Расход топлива":"Fuel used",
  "Все станки параллельно: ":"All machines in parallel: ",
  " д ":" d ",
  " за 1":" per 1",
  " шт":" pcs",
  "Предмет, например: Железный слиток":"Item, e.g. Iron ingot",
  "продают":"selling",
  "просят взамен":"asked in return",
  "везде":"anywhere",
  "покупают":"buying",
  "Цена за 1 шт":"Price per 1 pc",
  "Товар":"Goods",
  "Сделка":"Deal",
  "Платят":"Paid in",
  "Мин":"Min",
  "Медиана":"Median",
  "Макс":"Max",
  "Лотов":"Lots",
  "Предложения (":"Offers (",
  ", показаны первые ":", showing first ",
  "Отдаёт":"Gives",
  "Просит":"Asks",
  "Курс":"Rate",
  "Продавец":"Seller",
  "Где":"Where",
  "моё":"mine",
  "ничего не нашлось":"nothing found",
  "предложений нет":"no offers",
  "Собираю предложения со всех карт — это до пары минут, страница обновится сама…":"Collecting offers from all maps — this can take a couple of minutes, the page will update by itself…",
  "Обновлено ":"Updated ",
  "только что":"just now",
  " мин назад":" min ago",
  " · всего предложений: ":" · total offers: ",
  " · обновляю в фоне…":" · refreshing in background…",
  "Терминалы игроков и магазины на картах. Курс и цены — только для простых лотов «один товар за одну валюту»; сводка цен появляется при поиске.":"Player terminals and shops on maps. Rates and prices only for simple lots \"one item for one currency\"; the price summary appears when you search.",
  "Терминал":"Terminal",
  "  · лотов ":"  · lots ",
  " · продаж ":" · sales ",
  " · не заходил ":" · idle ",
  "На складе терминала: ":"In terminal storage: ",
  "Магазин · ":"Shop · ",
  "  · слотов ":"  · slots ",
  "Выручка: ":"Revenue: ",
  "Отдаю":"I give",
  "Прошу":"I ask",
  "Моя торговля":"My trade",
  "У вас пока нет участков.":"You have no territories yet.",
  " · участков: ":" · territories: ",
  " · вы здесь":" · you are here",
  "мой участок ":"my territory ",
  "вы здесь":"you are here",
  "загрузка карты…":"loading map…",
  "карта не загрузилась":"map failed to load",
  "Участки на этой карте (":"Territories on this map (",
  "Участок (X, Y)":"Territory (X, Y)",
  "Клетки":"Cells",
  "показать":"show",
  "Мои участки на карте":"My territories on the map",
  "повернуть против часовой на 45°":"rotate 45° counter-clockwise",
  "повернуть по часовой на 45°":"rotate 45° clockwise",
  "ко мне":"to me",
  "Видно ":"You see ",
  " клеток вокруг вас и вокруг ваших участков — остальное скрыто туманом. Зелёные квадраты — ваши участки, красная точка — вы. Карту можно тащить мышью, колесо — масштаб.":" cells around you and your territories — the rest is hidden by fog. Green squares are your territories, the red dot is you. Drag the map with the mouse, wheel to zoom.",
  "Моя история":"My history",
  "Панель записывает снимок раз в час с ":"The panel records a snapshot every hour since ",
  " — графики будут расти со временем.":" — the charts will grow over time.",
  "Снимки ещё не делались — первый появится в течение часа.":"No snapshots yet — the first one will appear within an hour.",
  "техов":"techs",
  "дата":"date",
  "уровень":"level",
  "рейтинг":"rating",
  "часов":"hours",
  "Вложено в исследования":"Invested in research",
  " (выходит ":" (yields ",
  " шт)":" pcs)",
  "в руках":"by hand",
  "Время":"Time",
  "изучена":"researched",
  "не изучена":"not researched",
  "не нужна":"not needed",
  "Станок":"Machine",
  "Из чего":"From",
  "Не крафтится — добывается или находится в мире.":"Not craftable — mined or found in the world.",
  "Используется в (":"Used in (",
  "На рынке: продают — ":"On the market: selling — ",
  " лот(ов), просят взамен — ":" lot(s), asked in return — ",
  "Искать на рынке":"Find on market",
  "Открыть в справочнике":"Open in handbook",
  "Справочник предметов":"Item handbook",
  "Свойства, как получить, какая технология нужна и куда предмет идёт дальше.":"Properties, how to get it, which technology is needed and what it is used for.",
  "Общий":"General",
  "Русский":"Russian",
  "Личные":"Private",
  "События":"Events",
  "Поиск по нику или тексту":"Search by nickname or text",
  "Сообщения нынешних участников вашего клана.":"Messages from current members of your clan.",
  "Только ваши личные сообщения — от вас и вам.":"Only your private messages — from you and to you.",
  "сообщений нет":"no messages",
  "вступил":"joined",
  "ушёл":"left",
  "роль":"role",
  "клан-технология":"clan technology",
  "переименован":"renamed",
  "слоты":"slots",
  "создан":"created",
  "распущен":"disbanded",
  "сейчас: ":"now: ",
  " · график появится, когда накопятся данные":" · the chart will appear once data accumulates",
  "мало данных":"not enough data",
  "время":"time",
  "Вы не состоите в клане.":"You are not in a clan.",
  "Участников":"Members",
  "Сейчас в игре":"In game now",
  "Клан-технологий":"Clan technologies",
  "Состав":"Members",
  "Роль":"Role",
  "Специализация":"Specialization",
  "Был":"Last seen",
  "сейчас":"now",
  " ч назад":" h ago",
  " дн назад":" d ago",
  "Рост клана (30 дней)":"Clan growth (30 days)",
  "очки":"points",
  "участников":"members",
  "работает":"running",
  "не запущен":"not running",
  "Сейчас онлайн":"Online now",
  "Пик за сутки":"Peak in 24 h", "Обновлено":"Updated", " (раз в 10 мин)":" (every 10 min)",
  "Онлайн за 24 часа":"Online over 24 hours",
  "игроков":"players",
  "пока нет данных":"no data yet",
  "Сезонный рейтинг":"Season rating",
  " ускор.":" boosters",
  "Торговцы":"Traders",
  "Продаж":"Sales",
  "Кланы":"Clans",
  "За 7 дней":"Last 7 days",
  "Сейчас на сервере (":"On the server now (",
  "никого":"nobody"
};
function L(s){ return LANG==="en"? (EN_DICT[s]!=null? EN_DICT[s] : s) : s; }
document.documentElement.lang=LANG;

var S={nick:"",tab:"me"};
try{ S.tab=localStorage.getItem("swp_tab")||"me"; }catch(e){}
var $=function(s){ return document.querySelector(s); };
function el(tag,a,kids){ var e=document.createElement(tag); a=a||{};
  for(var k in a){ if(k==="class") e.className=a[k]; else if(k.slice(0,2)==="on") e.addEventListener(k.slice(2),a[k]); else if(a[k]!=null) e.setAttribute(k,a[k]); }
  (kids||[]).forEach(function(c){ if(c==null) return; e.appendChild(typeof c==="object"? c : document.createTextNode(String(c))); });
  return e; }
function svgEl(tag,a,kids){ var e=document.createElementNS("http://www.w3.org/2000/svg",tag);
  for(var k in (a||{})) if(a[k]!=null) e.setAttribute(k,a[k]);
  (kids||[]).forEach(function(c){ if(c!=null) e.appendChild(typeof c==="string"? document.createTextNode(c):c); }); return e; }
// долгий расчёт: сервер отвечает 202 {job, stage, elapsed, left, done, total}, дальше спрашиваем
// /api/job, пока не придёт результат; onProg(j) — показать ход (без него — значок в шапке)
function api(p,body,onProg){
  var q=p; if(LANG==="en" && p.indexOf("/api/")===0 && p.indexOf("item-icons-png")<0) q+=(q.indexOf("?")<0?"?":"&")+"lang=en";
  var done=function(){ if(!onProg) busy(null); };
  return apiGo(q,body,onProg,0).then(function(x){ done(); return x; },function(e){ done(); throw e; });
}
function apiGo(q,body,onProg,retry){
  var o={headers:{}}; if(body!==undefined){ o.method="POST"; o.headers["Content-Type"]="application/json"; o.headers["X-Requested-With"]="swp"; o.body=JSON.stringify(body); }
  return fetch(q,o).then(function(r){ return apiResp(r,q,body,onProg,retry); });
}
function apiResp(r,q,body,onProg,retry){
  if(r.status===401){ S.nick=""; render(); throw {error:"auth"}; }
  return r.json().then(function(j){
    if(r.status===202 && j.job){ if(onProg) onProg(j); else busy(j);
      return new Promise(function(res){ setTimeout(res,300); }).then(function(){
        return fetch("/api/job?id="+encodeURIComponent(j.job)+(LANG==="en"?"&lang=en":"")); })
        .then(function(r2){ if(r2.status===404 && retry<2) return apiGo(q,body,onProg,retry+1);   // панель перезапустилась — спросить заново
          return apiResp(r2,q,body,onProg,retry); }); }
    if(!r.ok) throw j; return j; });
}
function fmtDur(t){ t=Math.max(0,Math.round(t)); return t<60? t+L(" с") : Math.floor(t/60)+L(" мин ")+(t%60)+L(" с"); }
function stageText(j){ var s=j.stage? (LANG==="en"? j.stage.en : j.stage.ru) : L("Считаю…");
  if(j.total) s+=" · "+Math.min((j.done||0)+1,j.total)+L(" из ")+j.total; return s; }
function timeText(e,left){ var s=L("прошло ")+fmtDur(e);
  if(left==null) return s+L(" · оценки времени пока нет — считаю впервые");
  if(left<1) return s+L(" · дольше обычного, почти готово…");
  return s+L(" · осталось ~")+fmtDur(left); }
function busy(j){ var b=$("#busy");
  if(!b){ var h=document.querySelector("header .sp"); if(!h) return; b=el("span",{id:"busy",class:"muted small"},[el("span",{class:"spin"}),el("span",{class:"ell"})]); h.parentNode.insertBefore(b,h); }
  b.style.display=j? "inline-flex" : "none"; if(j) b.lastChild.textContent=stageText(j)+" · "+fmtDur(j.elapsed); }
// блок загрузки: этап, полоса (по числу карт или по оценке времени, иначе «бегущая»), прошло/осталось
function loader(){
  var st=el("div",{class:"ld-st"},[L("Загрузка…")]), fill=el("i"), bar=el("div",{class:"bar ind"},[fill]),
      tm=el("div",{class:"muted small"}), wm=el("div",{class:"muted small"});
  var w=el("div",{class:"ld",role:"status","aria-live":"polite"},[el("div",{class:"row"},[el("span",{class:"spin"}),st]),bar,tm,wm,
      el("div",{class:"sk",style:"width:70%"}),el("div",{class:"sk",style:"width:90%"}),el("div",{class:"sk",style:"width:55%"})]);
  var j=null, at=0, t0=Date.now();
  function paint(){
    if(!j){ var e0=(Date.now()-t0)/1000; if(e0>=2) tm.textContent=L("прошло ")+fmtDur(e0); return; }
    var dt=(Date.now()-at)/1000, e=j.elapsed+dt, left=j.left==null? null : j.left-dt, f=null;
    st.textContent=stageText(j); tm.textContent=timeText(e,left);
    if(j.total) f=(j.done||0)/j.total; else if(left!=null) f=e/(e+Math.max(left,1));
    if(f==null){ bar.className="bar ind"; fill.style.width=""; } else { bar.className="bar"; fill.style.width=Math.round(Math.min(f,.97)*100)+"%"; }
    wm.textContent=j.warm? L("Сервер сейчас обновляет данные карт (")+j.warm.done+L(" из ")+j.warm.total+L(") — поэтому дольше обычного") : "";
  }
  var tick=setInterval(function(){ if(!w.isConnected && Date.now()-t0>3000){ clearInterval(tick); return; } paint(); },1000);
  w.upd=function(x){ j=x; at=Date.now(); paint(); };
  return w;
}
function boxProg(box){ return function(j){ var x=box.querySelector(".ld"); if(x&&x.upd) x.upd(j); }; }
function fmtAgo(s){ s=Math.round(s/60); return s<1? L("только что") : s<60? s+L(" мин назад") : Math.round(s/60)+L(" ч назад"); }
// показали старое (сервер пересчитывает в фоне): тихо переспрашиваем, свежее — по кнопке, без прыжков страницы
function staleBar(box,path,draw,age){
  var b=el("div",{class:"stale small"},[el("span",{class:"spin"}),L("Данные от ")+fmtAgo(age)+L(" — свежие уже считаются")]);
  var n=0;
  (function again(){ setTimeout(function(){ if(!b.isConnected) return;
    api(path,undefined,function(){}).then(function(d){ if(!b.isConnected) return;
      if(d._stale){ if(++n<40) again(); return; }
      b.innerHTML=""; b.className="stale fresh small";
      b.appendChild(el("span",{},[L("Свежие данные готовы")]));
      b.appendChild(el("button",{type:"button",onclick:function(){ box.innerHTML=""; draw(d); }},[L("Показать")]));
    }).catch(function(){}); },3000); })();
  return b;
}
var ERR={bad_login:L("Неверный ник или пароль"), throttled:L("Слишком много попыток, подождите"), auth:L("Сессия истекла"), internal:L("Ошибка сервера")};
function errText(e){ return (e&&(ERR[e.error]||e.error))||L("Нет связи с сервером"); }
function errBox(e){ return el("div",{class:"msg err"},[errText(e)]); }

// ---- журнал действий для GM: вкладки, клики, ввод в поиск/фильтры (пароли не шлём) ----
var TRK=[],TRKT=null,TRKTAB=null,TRKIN={},TRK_SECRET=/pass|парол|token|токен|secret|секрет|key|ключ|code|код/i;
function trkOn(){ return !!S.nick; }
function trkName(x){ var lb=x.closest&&x.closest("label");
  return x.id||x.name||x.getAttribute("placeholder")||x.getAttribute("aria-label")||x.title||(lb? (lb.innerText||"").replace(/\s+/g," ").trim().slice(0,40):"")||x.tagName.toLowerCase(); }
function trkLabel(x){ var s=x.id||x.getAttribute("aria-label")||x.title||"", tx=(x.innerText||x.value||"").replace(/\s+/g," ").trim().slice(0,80);
  return s&&tx&&s!==tx? s+" «"+tx+"»" : (tx||s||x.tagName.toLowerCase()); }
function trk(a,d){ if(!trkOn()) return; TRK.push({a:a,tab:S.tab,d:String(d==null?"":d).slice(0,300)});
  if(TRK.length>=50) trkFlush(); else if(!TRKT) TRKT=setTimeout(trkFlush,5000); }
function trkFlush(){ clearTimeout(TRKT); TRKT=null; if(!TRK.length) return; if(!trkOn()){ TRK=[]; return; }
  var b=TRK.splice(0,60);
  try{ fetch("/api/track",{method:"POST",keepalive:true,headers:{"Content-Type":"application/json","X-Requested-With":"swp"},body:JSON.stringify({ev:b})}).catch(function(){}); }catch(e){} }
function trkSecret(x){ return x.type==="password"||TRK_SECRET.test(trkName(x)); }
document.addEventListener("click",function(e){ var x=e.target&&e.target.closest&&e.target.closest("button,a,summary,th,[onclick]");
  if(x) trk("click",trkLabel(x)); },true);
document.addEventListener("change",function(e){ var x=e.target; if(!x||trkSecret(x)) return;
  if(x.tagName==="SELECT") trk("change",trkName(x)+" = "+(x.selectedIndex>=0&&x.options[x.selectedIndex]? x.options[x.selectedIndex].text : x.value));
  else if(x.type==="checkbox"||x.type==="radio") trk("change",trkName(x)+" = "+(x.checked?"вкл":"выкл"));
  else if(x.type==="file") trk("change",trkName(x)+" = файл "+((x.files&&x.files[0]&&x.files[0].name)||"")); },true);
document.addEventListener("input",function(e){ var x=e.target;
  if(!x||trkSecret(x)||x.tagName==="SELECT"||x.type==="checkbox"||x.type==="radio"||x.type==="file") return;
  var k=trkName(x); clearTimeout(TRKIN[k]); TRKIN[k]=setTimeout(function(){ trk("input",k+" = "+x.value); },1200); },true);
document.addEventListener("visibilitychange",function(){ if(document.hidden) trkFlush(); });
window.addEventListener("pagehide",trkFlush);
function trkTab(){ if(trkOn() && S.tab!==TRKTAB){ TRKTAB=S.tab; trk("tab",S.tab); } }
function card(title,kids){ return el("div",{class:"card"},[title? el("h3",{},[title]):null].concat(kids)); }
function table(head,rows,mk){ var t=el("table",{},[el("tr",{},head.map(function(h){ return el("th",{},[h]); }))]);
  rows.forEach(function(r){ t.appendChild(el("tr",{},mk(r).map(function(c){ return el("td",{},[c]); }))); }); return t; }
function kv(pairs){ var d=el("div",{class:"kv"}); pairs.forEach(function(p){ if(p[1]==null||p[1]==="") return; d.appendChild(el("div",{},[p[0]])); d.appendChild(el("div",{},[p[1]])); }); return d; }
function load(box,path,draw){ box.innerHTML=""; var ld=loader(); box.appendChild(ld);
  api(path,undefined,ld.upd).then(function(d){ box.innerHTML=""; draw(d);
    if(d && d._stale) box.insertBefore(staleBar(box,path,draw,d._stale), box.firstChild); })
  .catch(function(e){ box.innerHTML=""; box.appendChild(errBox(e)); }); }
function fmtMin(m){ if(m==null) return ""; var h=Math.floor(m/60), mm=Math.round(m%60); return h? h+L(" ч ")+mm+L(" мин") : mm+L(" мин"); }

// ---------------------------------------------------------------- вход
// главная до входа: сводка сервера (как вкладка «Сервер») + вход для тех, кому нужен кабинет
function renderLanding(){
  // настоящая <form> с name/autocomplete — браузер сам предложит сохранить ник и пароль
  var nick=el("input",{name:"username",placeholder:L("Ник в игре"),autocomplete:"username"});
  var code=el("input",{name:"password",type:"password",placeholder:L("Пароль из игры"),autocomplete:"current-password"});
  var rem=el("input",{type:"checkbox",id:"rem",style:"width:auto;margin:0"});
  try{ rem.checked=localStorage.getItem("swp_rem")!=="0"; }catch(e){ rem.checked=true; }
  var msg=el("div",{class:"msg err",style:"display:none"});
  function go(ev){ ev.preventDefault(); msg.style.display="none";
    try{ localStorage.setItem("swp_rem",rem.checked?"1":"0"); }catch(e){}
    api("/api/login",{nick:nick.value,code:code.value,remember:rem.checked}).then(function(d){ S.nick=d.nick;
        api("/api/session").then(function(x){ S.staff=x.staff||null; render(); }).catch(function(){ render(); }); })
      .catch(function(e){ msg.textContent=errText(e)+(e.retry? " ("+e.retry+L(" с)"):""); msg.style.display=""; }); }
  var form=el("form",{class:"login card",method:"post",action:"#",onsubmit:go},[el("h3",{},[L("Вход для игроков")]),
    el("p",{class:"muted small"},[L("Ник и пароль — те же, что при входе на сервер. После входа — профиль, исследования, карта, сундуки, рынок, чат и клан.")]), nick, code,
    el("label",{for:"rem",class:"row small",style:"margin:0 0 12px;cursor:pointer"},[rem,L("Запомнить меня на 30 дней")]),
    el("button",{class:"pri",type:"submit",style:"width:100%"},[L("Войти")]), el("div",{style:"margin-top:10px"},[msg])]);
  var info=el("div");
  $("#main").appendChild(el("div",{class:"landing"},[info, el("div",{class:"landing-side"},[form])]));
  tabServer(info,"/api/public");
}

// ---------------------------------------------------------------- каркас
var TABS=[["me",L("Профиль")],["journal",L("Журнал")],["hist",L("История")],["where",L("Где лежит?")],["tech",L("Изучение")],["craft",L("Крафт")],["book",L("Справочник")],["market",L("Рынок")],["map",L("Карта")],["space",L("Космос")],["transport",L("Транспорт")],["chests",L("Сундуки")],["clan",L("Клан")],["chat",L("Чат")],["server",L("Сервер")]];
// иконки предметов: атлас item_icons.png, клетка по индексу; ключ — slug или русское имя
var ICONS=null;
function ico(key,size){
  if(!ICONS||ICONS.none||!key) return null;
  var slug=(ICONS.idx[key]!=null)? key : ICONS.label[key], i=ICONS.idx[slug];
  if(i==null) return null;
  size=size||20;
  return el("span",{class:"ico",style:"background-image:url(/api/item-icons-png?v="+ICONS.v+");width:"+size+"px;height:"+size+"px;background-position:-"+((i%ICONS.cols)*size)+"px -"+(Math.floor(i/ICONS.cols)*size)+"px;"
    +"background-size:"+(ICONS.cols*size)+"px auto"});
}
// кнопка-плашка предмета: иконка + название (+ количество); по клику — действие
function itemBtn(id,name,n,onclick,title){
  return el("button",{class:"ibtn",type:"button",title:title||null,onclick:function(e){ e.preventDefault(); onclick(id); }},
    [ico(id,20), name, n!=null? el("span",{class:"n"},["×"+n]) : null]);
}
function goBook(id){ try{ localStorage.setItem("swp_book",id); }catch(e){} S.tab="book"; render(); window.scrollTo(0,0); }
function goCraft(id){ try{ localStorage.setItem("swp_craft_go",id); }catch(e){} S.tab="craft"; render(); window.scrollTo(0,0); }
function withIco(key,label,size){ var i=ico(key,size); return i? el("span",{class:"iname"},[i,label]) : label; }
// ---- вход в админку для стаффа: отдельный админский пароль (первый раз — задать)
function openAdminEnter(){
  var first=!(S.staff&&S.staff.linked);
  var p1=el("input",{type:"password",autocomplete:first?"new-password":"current-password",placeholder:first?L("Новый админский пароль (от 8 символов)"):L("Админский пароль"),style:"width:100%;margin-bottom:8px"});
  var p2=first? el("input",{type:"password",autocomplete:"new-password",placeholder:L("Повторите пароль"),style:"width:100%;margin-bottom:8px"}) : null;
  var msg=el("div",{class:"msg err",style:"display:none;margin-top:8px"});
  var bg=el("div",{style:"position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:50;display:flex;align-items:center;justify-content:center;padding:16px"});
  function close(){ bg.remove(); }
  function go(ev){ ev.preventDefault(); msg.style.display="none";
    if(first&&p1.value!==p2.value){ msg.textContent=L("Пароли не совпадают"); msg.style.display=""; return; }
    api("/api/admin-enter", first? {new_password:p1.value} : {password:p1.value}).then(function(d){
      if(d.ok){ location.href=d.url||"/admin/"; return; }
      if(d.need_setup){ S.staff.linked=false; close(); openAdminEnter(); } })
      .catch(function(e){ msg.textContent= e.error==="bad_password"? L("Неверный админский пароль") : e.error==="weak"? L("Пароль: не короче 8 символов, не игровой и не ник") : errText(e)+(e.retry? " ("+e.retry+L(" с)"):""); msg.style.display=""; }); }
  var form=el("form",{class:"card",style:"max-width:380px;width:100%",onsubmit:go},[
    el("h3",{},[L("Админ-панель")]),
    el("p",{class:"muted small"},[first? L("Задайте отдельный админский пароль — не такой, как в игре. Он понадобится при каждом входе в админку.") : L("Введите ваш админский пароль (не игровой).")]),
    p1, p2, el("div",{class:"row"},[el("button",{class:"pri",type:"submit"},[L("Войти")]), el("button",{type:"button",onclick:close},[L("Отмена")])]), msg]);
  bg.addEventListener("click",function(e){ if(e.target===bg) close(); });
  bg.appendChild(form); document.body.appendChild(bg); p1.focus();
}
function setLang(v){ try{ localStorage.setItem("swp_lang",v); }catch(e){} location.reload(); }
// «Пересчитать»: своё — сразу, изменившиеся карты и рынок — в фоне (сервер пускает раз в 30 с)
var REFRESH_TABS={me:1,journal:1,where:1,tech:1,market:1,map:1,space:1,transport:1,chests:1,clan:1};
function refreshBar(){
  var msg=el("span",{class:"muted small"});
  var b=el("button",{type:"button",title:L("Пересчитать данные этой вкладки"),onclick:function(){
    b.disabled=true; msg.textContent=L("Считаю…");
    api("/api/refresh",{tab:S.tab}).then(function(d){ render();
        if(d.pending_maps){ var x=$("#rfmsg"); if(x) x.textContent=L("Карты пересчитываются в фоне — обновите вкладку через минуту"); } })
      .catch(function(e){ b.disabled=false; msg.textContent=e&&e.error==="throttled"? L("Можно раз в 30 с, ещё ")+e.retry+L(" с") : errText(e); });
  }},["⟳ "+L("Пересчитать")]);
  return el("div",{class:"row",style:"justify-content:flex-end;margin-bottom:8px;gap:8px"},[el("span",{id:"rfmsg",class:"muted small"}),msg,b]);
}
function render(){
  var ab=$("#admbtn"); if(ab){ ab.style.display=(S.nick&&S.staff)?"":"none"; ab.textContent=L("Админка"); ab.onclick=openAdminEnter; }
  var pt=$("#playtxt"); if(pt) pt.textContent=L("Играть");
  var lb=$("#lang"); if(lb){ lb.textContent=LANG==="en"? "RU" : "EN"; lb.onclick=function(){ setLang(LANG==="en"? "ru" : "en"); }; }
  if(S.nick && ICONS===null){ ICONS={none:true};
    api("/api/item-icons").then(function(d){ ICONS=d; if(!d.none) render(); }).catch(function(){}); }
  var m=$("#main"), nav=$("#nav"), who=$("#who"); m.innerHTML=""; nav.innerHTML=""; who.innerHTML="";
  if(!S.nick){ nav.style.display="none"; return renderLanding(); }
  nav.style.display="";
  who.appendChild(el("span",{class:"nk"},[S.nick+"  "]));
  if(S.viewAs){
    m.appendChild(el("div",{class:"msg",style:"border-color:var(--warn);color:var(--warn);margin-bottom:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap"},[
      "👁 "+L("Просмотр глазами игрока ")+S.nick+" · GM "+S.viewAs+" · "+L("только чтение"),
      el("button",{class:"pri",onclick:function(){ api("/api/view-exit",{}).finally(function(){ location.href="/"; }); }},[L("Выйти из просмотра")])]));
  } else
  who.appendChild(el("button",{onclick:function(){ api("/api/logout",{}).finally(function(){ S.nick=""; render(); }); }},[L("Выйти")]));
  TABS.forEach(function(t){ nav.appendChild(el("button",{class:S.tab===t[0]?"on":"",onclick:function(){
    S.tab=t[0]; try{ localStorage.setItem("swp_tab",S.tab); }catch(e){} render(); }},[t[1]])); });
  if(REFRESH_TABS[S.tab]) m.appendChild(refreshBar());
  ({me:function(m){ var r=el("div"); m.appendChild(r); tabMe(m); ratingCard(r); },
    journal:tabJournal,hist:tabHist,where:tabWhere,tech:tabTech,craft:tabCraft,book:tabBook,
    market:function(m){ tabMarket(m); m.appendChild(priceCard()); },
    map:tabMap,space:tabSpace,transport:tabTransport,chests:tabChests,ships:tabTransport,clan:tabClan,chat:tabChat,
    server:tabServer}[S.tab]||tabMe)(m);
  trkTab();
}

// ---------------------------------------------------------------- профиль
var PARAM={0:L("Энергия"),1:L("Сытость"),2:L("Здоровье"),3:L("Меткость"),4:L("Скорость движения"),5:L("Скорость действия"),6:L("Скорость атаки"),
  7:L("Генетика A"),8:L("Генетика B"),9:L("Генетика C"),10:L("Генетика D"),11:L("Кислород"),12:L("Очки генетики")};
var LPARAM={0:L("Опыт"),1:L("Уровень"),2:L("Очки распределения")};
function invTable(rows){ if(!rows||!rows.length) return el("div",{class:"muted"},[L("пусто")]);
  return el("div",{class:"scroll"},[table([L("Предмет"),L("Кол-во"),L("Прочность")],rows,function(r){ return [withIco(r.name,r.name,24), r.count, r.durability==null?"":r.durability]; })]); }
function tabMe(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/me",function(d){
    var p=d.profile, r=d.research;
    var head=card(d.name,[kv([
      [L("Статус"), el("span",{class:"pill "+(d.online?"ok":"")},[d.online?L("в игре"):L("не в игре")])],
      [L("Уровень"),p.level],[L("Клан"),p.clan_name? p.clan_name+(p.clan_role!=null?" ("+[L("Лидер"),L("Офицер"),L("Участник"),L("Капрал")][p.clan_role]+")":""):"—"],
      [L("Очки клана"),p.clan_point],[L("Рейтинг"),p.rating],[L("Наиграно"),p.playtime_h+L(" ч")],
      [L("Сессий"),d.sessions.total? d.sessions.total+L(" · в среднем ")+d.sessions.avg_min+L(" мин"):""],
      [L("Первый вход"),p.first_seen],
      p.banned? [L("Бан"), el("span",{class:"pill err"},[p.ban_expires_in_h? L("ещё ")+p.ban_expires_in_h+L(" ч"):L("да")])] : ["",""] ]),
      el("h3",{style:"margin-top:14px"},[L("Исследования")]),
      kv([[L("Сейчас изучается"), r.current? r.current_name+(r.remaining_min!=null?L(" · осталось ")+fmtMin(r.remaining_min):"") : L("ничего")],
        [L("Изучено технологий"), r.done_count],[L("Вложено времени"), r.invested_h+L(" ч")],[L("Ускорители"), r.booster]])]);
    var params=(d.avatar.params||[]).map(function(x){
      var pct=x.max? Math.max(0,Math.min(100,100*x.val/x.max)):null;
      return el("div",{style:"margin-bottom:6px"},[el("div",{class:"row small",style:"justify-content:space-between"},[
        el("span",{},[PARAM[x.type]||("#"+x.type)]), el("span",{class:"muted"},[(Math.round(x.val*10)/10)+(x.max?" / "+Math.round(x.max*10)/10:"")])]),
        pct!=null? el("div",{class:"bar"},[el("i",{style:"width:"+pct+"%"})]) : null]); });
    var lp=(d.avatar.long_params||[]).map(function(x){ return [LPARAM[x.type]||("#"+x.type), x.val]; });
    var av=card(L("Аватар"),[kv(lp), el("div",{style:"margin-top:10px"},params)]);
    var ab=card(L("Способности")+((d.avatar.abilities||[]).length?" ("+d.avatar.abilities.length+")":""),[(d.avatar.abilities||[]).length?
      el("div",{class:"chips grow"},d.avatar.abilities.map(function(a){ return el("span",{class:"chip"},[a]); }))
      : el("div",{class:"muted"},[L("нет")])]);
    var pos=d.position||{};
    var terr=(pos.territories||[]).length? el("div",{class:"grow"},[table([L("Карта"),"X","Y"],pos.territories,function(t){ return [t.map_name,t.x,t.y]; })])
      : el("div",{class:"muted"},[L("нет территорий")]);
    var where=card(L("Где я"),[kv([[L("Карта"),pos.map_name],[L("Координаты"),pos.x!=null? Math.round(pos.x)+", "+Math.round(pos.y):""],
      [L("Точка возрождения"),pos.respawn? pos.respawn.map_name+" · "+Math.round(pos.respawn.x||0)+", "+Math.round(pos.respawn.y||0):""]]),
      el("div",{class:"muted small",style:"margin:10px 0 4px"},[L("Мои территории")]), terr]);
    ab.classList.add("fill"); where.classList.add("fill");
    box.appendChild(el("div",{class:"grid"},[head,av,ab,where]));
    box.appendChild(el("div",{class:"grid"},[
      card(L("Склад")+(d.avatar.stash_size?" ("+d.avatar.stash.length+" / "+d.avatar.stash_size+")":""),[invTable(d.avatar.stash)]),
      card(L("С собой")+(d.avatar.carry_size?" ("+d.avatar.carry.length+" / "+d.avatar.carry_size+")":""),[invTable(d.avatar.carry)])]));
    var extra=[];
    var sc=function(t){ return el("div",{class:"scroll",style:"max-height:320px"},[t]); };
    if(d.friends.length) extra.push(card(L("Друзья (")+d.friends.length+")",[sc(table([L("Игрок"),L("Уровень"),L("Клан")],d.friends,function(f){
      return [el("span",{},[f.online? el("span",{class:"pill ok",title:L("в игре")},["●"]):null," "+f.name]), f.level==null?"":f.level, f.clan||"—"]; }))]));
    if(d.deaths.length) extra.push(card(L("Последние смерти"),[sc(table([L("Когда"),L("Что")],d.deaths,function(x){ return [x.ts,x.event]; }))]));
    if(d.rewards.length) extra.push(card(L("Награды за рейтинг"),[sc(table([L("Когда"),L("Награда")],d.rewards,function(x){ return [x.ts,x.reward]; }))]));
    if(extra.length) box.appendChild(el("div",{class:"grid"},extra));
  });
}

// ---------------------------------------------------------------- изучение
// Схема «метро»: первая ветка продолжает строку, остальные дети — новые строки.
function techScheme(nodes,done,cur,hl,onPick){
  var byId={},kids={},roots=[]; nodes.forEach(function(n){ byId[n.id]=n; });
  nodes.forEach(function(n){ if(n.parent&&byId[n.parent]) (kids[n.parent]=kids[n.parent]||[]).push(n.id); else roots.push(n.id); });
  var pos={},rowStart=[],nRows=0,maxX=0;
  function place(id,x,row){ pos[id]={x:x,row:row}; if(x>maxX) maxX=x;
    (kids[id]||[]).forEach(function(c,i){ if(i===0) place(c,x+1,row); else { var r=nRows++; rowStart[r]=c; place(c,x+1,r); } }); }
  roots.forEach(function(id){ var r=nRows++; rowStart[r]=id; place(id,0,r); });
  var LBL=150,P=21,C=15,W=LBL+(maxX+1)*P+8,H=nRows*P+6;
  function cx(id){ return LBL+pos[id].x*P; } function cy(id){ return 3+pos[id].row*P; }
  var svg=svgEl("svg",{width:W,height:H,viewBox:"0 0 "+W+" "+H,style:"display:block;font-family:inherit"}), prev=null;
  rowStart.forEach(function(id,r){ var f=byId[id].family||"";
    svg.appendChild(svgEl("text",{x:LBL-8,y:3+r*P+C-3,"text-anchor":"end","font-size":"11",fill:f===prev?"var(--line)":"var(--mut)"},[f===prev?"↳":f])); prev=f; });
  nodes.forEach(function(n){ if(!n.parent||!pos[n.parent]) return;
    var px=cx(n.parent)+C/2,py=cy(n.parent)+C/2,x=cx(n.id),y=cy(n.id)+C/2;
    var d=pos[n.parent].row===pos[n.id].row? "M"+(px+C/2)+" "+py+" H"+x : "M"+px+" "+(py+C/2)+" V"+y+" H"+x;
    var h=hl&&hl[n.id];
    svg.appendChild(svgEl("path",{d:d,fill:"none",stroke:h?"var(--warn)":(done[n.parent]?"var(--mut)":"var(--line)"),"stroke-width":h?"2.2":"1.2"})); });
  var cnt={done:0,avail:0,lock:0};
  nodes.forEach(function(n){ var st,fill,stroke;
    if(done[n.id]){ st=L("изучено"); fill=stroke="var(--ok)"; cnt.done++; }
    else if(cur===n.id){ st=L("изучается"); fill=stroke="var(--warn)"; }
    else if(!n.parent||!byId[n.parent]||done[n.parent]){ st=L("доступно"); fill="transparent"; stroke="var(--acc)"; cnt.avail++; }
    else { st=L("закрыто"); fill="transparent"; stroke="var(--line)"; cnt.lock++; }
    var h=hl&&hl[n.id];
    var tip=n.label+(n.cost_h!=null?L("\nВремя: ")+n.cost_h+L(" ч"):"")+"\n"+st+((n.unlocks&&n.unlocks.length)?L("\nОткрывает: ")+n.unlocks.join(", "):"");
    var g=svgEl("g",{style:"cursor:pointer"},[svgEl("title",{},[tip]),svgEl("rect",{x:cx(n.id),y:cy(n.id),width:C,height:C,rx:3,fill:fill,
      stroke:h?"var(--warn)":stroke,"stroke-width":h?2.4:1.4})]);
    g.addEventListener("click",function(){ onPick(n); }); svg.appendChild(g); });
  return {svg:svg,cnt:cnt};
}
function tabTech(m){
  var box=el("div"), ld=loader(); m.appendChild(box); box.appendChild(ld);
  Promise.all([api("/api/tech-tree",undefined,ld.upd),api("/api/me",undefined,ld.upd)]).then(function(r){
    ld.remove();
    var tree=r[0], me=r[1], by={};
    var nodes=tree.nodes.filter(function(n){ return !n.clan; });
    nodes.forEach(function(n){ by[n.id]=n; });
    var done={}; (me.research.tech_list||[]).forEach(function(t){ done[t]=true; });
    var holder=el("div",{style:"overflow:auto;max-height:640px;border:1px solid var(--line);border-radius:8px;padding:6px"});
    var info=el("div",{style:"margin-top:10px"},[el("div",{class:"muted small"},[L("Нажмите на технологию — покажу путь до неё и сколько осталось.")])]);
    var legend=el("div",{class:"row small muted",style:"margin-bottom:6px"});
    function draw(hl){ holder.innerHTML=""; var s=techScheme(nodes,done,me.research.current,hl,pick); holder.appendChild(s.svg);
      legend.textContent=L("Изучено ")+s.cnt.done+" / "+nodes.length+L(" · доступно сейчас ")+s.cnt.avail+L(" · закрыто ")+s.cnt.lock; }
    function pick(n){
      var chain=[],c=n,g=0; while(c&&g++<200){ chain.unshift(c); c=c.parent? by[c.parent]:null; }
      var hl={}; chain.forEach(function(x){ hl[x.id]=true; }); draw(hl);
      var miss=chain.filter(function(x){ return !done[x.id]; }), h=0; miss.forEach(function(x){ h+=x.cost_h||0; });
      info.innerHTML="";
      info.appendChild(card(n.label,[
        el("div",{},[miss.length? L("Осталось: ")+miss.length+L(" шаг(ов) · ~")+(Math.round(h*10)/10)+L(" ч") : el("span",{class:"pill ok"},[L("изучено")])]),
        el("div",{class:"chips",style:"margin-top:6px"},chain.map(function(x){ return el("span",{class:"chip",style:done[x.id]?"color:var(--ok);border-color:var(--ok)":""},[(done[x.id]?"✓ ":"")+x.label]); })),
        (n.unlocks&&n.unlocks.length)? el("div",{class:"small",style:"margin-top:8px"},[L("Открывает: ")+n.unlocks.join(", ")]) : null]));
    }
    draw(null);
    var cur=me.research.current? card(L("Сейчас"),[kv([[L("Изучается"),me.research.current_name],[L("Осталось"),fmtMin(me.research.remaining_min)]])]) : null;
    box.appendChild(el("div",{},[cur, card(L("Схема изучения"),[legend,holder,info])]));
  }).catch(function(e){ ld.remove(); box.appendChild(errBox(e)); });
}

// ---------------------------------------------------------------- крафт
function fmtSec(t){ t=Math.round(t||0); if(t<60) return t+L(" с");
  var d=Math.floor(t/86400), h=Math.floor(t%86400/3600), mm=Math.round(t%3600/60);
  return (d? d+L(" д ") : "")+(d||h? h+L(" ч ") : "")+mm+L(" мин"); }
// калькулятор: список «что крафтим» -> ресурсы по рецепту -> базовые ресурсы -> время на верстаках и станках
function tabCraft(m){
  var byName={}, rows=[], out=el("div",{style:"margin-top:10px"}), list=el("div");
  var dl=el("datalist",{id:"cr-dl"});
  api("/api/craft-catalog").then(function(d){ (d.items||[]).forEach(function(it){ byName[it.name.toLowerCase()]=it.id; dl.appendChild(el("option",{value:it.name})); }); }).catch(function(){});
  function save(){ try{ localStorage.setItem("swp_craft_list",JSON.stringify(rows.map(function(r){ return [r.inp.value,r.qty.value]; }))); }catch(e){} }
  function addRow(name,n){
    var r={inp:el("input",{list:"cr-dl",placeholder:L("Что скрафтить?"),style:"min-width:240px",value:name||""}),
           qty:el("input",{type:"number",min:"1",value:String(n||1),style:"width:80px"})};
    r.box=el("div",{class:"row",style:"margin-bottom:6px"},[r.inp,r.qty,el("button",{type:"button",title:L("Убрать"),onclick:function(){
      rows.splice(rows.indexOf(r),1); r.box.remove(); if(!rows.length) addRow(); save(); }},["✕"])]);
    r.inp.addEventListener("keydown",function(e){ if(e.key==="Enter") calc(); });
    r.inp.addEventListener("change",save); r.qty.addEventListener("change",save);
    rows.push(r); list.appendChild(r.box); return r;
  }
  function itemCell(r){ return itemBtn(r.id,r.name,null,goBook,L("Открыть в справочнике")); }
  // список-«чеклист»: галочка справа зачёркивает ресурс; отметки — в localStorage (удобство одного игрока)
  var got={}; try{ got=JSON.parse(localStorage.getItem("swp_craft_got")||"{}")||{}; }catch(e){}
  function saveGot(){ try{ localStorage.setItem("swp_craft_got",JSON.stringify(got)); }catch(e){} }
  function checkTable(sec,rs){
    var t=table([L("Ресурс"),L("Нужно"),L("Есть")],rs,function(r){
      var k=sec+":"+r.id, cb=el("input",{type:"checkbox",title:L("Отметить: уже есть")});
      cb.checked=!!got[k];
      cb.addEventListener("change",function(){ if(cb.checked) got[k]=1; else delete got[k]; saveGot();
        cb.closest("tr").classList.toggle("got",cb.checked); });
      return [itemCell(r),r.count,cb]; });
    Array.prototype.forEach.call(t.querySelectorAll("input[type=checkbox]"),function(cb){ if(cb.checked) cb.closest("tr").classList.add("got"); });
    return t;
  }
  function calc(){
    var q=rows.map(function(r){ var v=r.inp.value.trim(); if(!v) return null;
      return encodeURIComponent(byName[v.toLowerCase()]||v)+"*"+(parseInt(r.qty.value)||1); }).filter(Boolean);
    if(!q.length) return; save();
    load(out,"/api/craft-calc?items="+q.join(","),function(d){
      if(!d.ok){ out.appendChild(errBox(d)); return; }
      var k=[];
      if(d.bad&&d.bad.length) k.push(el("div",{class:"msg err"},[L("Нет рецепта: ")+d.bad.join(", ")]));
      k.push(el("div",{style:"display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px"},d.items.map(function(x){ return itemBtn(x.id,x.name,x.qty,goBook,L("Открыть в справочнике")); })));
      k.push(el("h3",{style:"margin-top:10px"},[L("1. Ресурсы по рецепту")]));
      k.push(el("p",{class:"muted small"},[L("Что уходит прямо в рецепты этого списка.")]));
      var dt=checkTable("d",d.direct), rt=checkTable("r",d.raw);
      k.push(dt);
      k.push(el("h3",{style:"margin-top:14px"},[L("2. Базовые ресурсы")]));
      k.push(el("p",{class:"muted small"},[L("Всё разложено до сырья, которое добывается или находится в мире.")]));
      k.push(rt);
      k.push(el("button",{type:"button",class:"small",style:"margin-top:6px",onclick:function(){ got={}; saveGot();
        [dt,rt].forEach(function(t){ Array.prototype.forEach.call(t.querySelectorAll("input[type=checkbox]"),function(cb){ cb.checked=false; cb.closest("tr").classList.remove("got"); }); }); }},[L("Снять отметки")]));
      k.push(el("h3",{style:"margin-top:14px"},[L("3. Время")]));
      if(d.hand.length){
        k.push(el("div",{class:"muted small"},[L("Ручной крафт: ")+fmtSec(d.hand_time_s)+L(" (при скорости действия 1; клановый бонус — вдвое быстрее)")]));
        k.push(table([L("Верстак"),L("Крафтов"),L("Время"),L("Что делаем")],d.hand,function(h){
          return [h.name||L("в руках"),h.crafts,fmtSec(h.time_s),itemsEl(h.items)]; }));
      }
      if(d.machines.length){
        // настройки станков (топливо и число по типу) — в localStorage, это удобство одного игрока
        var mcfg={}; try{ mcfg=JSON.parse(localStorage.getItem("swp_craft_mach")||"{}")||{}; }catch(e){}
        var fuelBy={}; (d.fuels||[]).forEach(function(f){ fuelBy[f.id]=f; });
        var mt=el("div"), tot=el("div",{class:"muted small",style:"margin-top:6px"});
        var calcM=function(x){ var c=mcfg[x.id]||{}, n=Math.max(1,parseInt(c.n)||1), f=fuelBy[c.fuel]||fuelBy[d.fuel_default]||(d.fuels||[])[0];
          // за такт станок берёт не больше 1 топлива и делает не больше 1 порции
          var ticks=f? Math.max(x.portions, Math.ceil(x.energy/f.energy)) : x.portions;
          return {n:n,f:f,time:Math.ceil(ticks/n)*d.tick_s,fuel:f? Math.ceil(x.energy/f.energy) : null}; };
        var saveM=function(){ try{ localStorage.setItem("swp_craft_mach",JSON.stringify(mcfg)); }catch(e){} };
        var drawTot=function(){ var mx=0; d.machines.forEach(function(x){ mx=Math.max(mx,calcM(x).time); });
          tot.textContent=L("Все станки параллельно: ")+fmtSec(mx); };
        mt.appendChild(table([L("Станок"),L("Порций"),L("Сколько станков"),L("Топливо"),L("Время"),L("Расход топлива")],d.machines,function(x){
          var c=mcfg[x.id]=mcfg[x.id]||{}, r=calcM(x);
          var tm=el("span",{},[fmtSec(r.time)]), fu=el("span");
          var drawFu=function(){ var r=calcM(x); tm.textContent=fmtSec(r.time); fu.innerHTML="";
            fu.appendChild(r.f? withIco(r.f.id,"~"+r.fuel+" × "+r.f.name,18) : document.createTextNode(String(x.energy))); drawTot(); };
          var n=el("input",{type:"number",min:"1",value:String(r.n),style:"width:70px"});
          n.addEventListener("input",function(){ c.n=Math.max(1,parseInt(n.value)||1); saveM(); drawFu(); });
          var sel=el("select",{},(d.fuels||[]).map(function(f){ return el("option",{value:f.id},[f.name+" ("+f.energy+")"]); }));
          if(r.f) sel.value=r.f.id;
          sel.addEventListener("change",function(){ c.fuel=sel.value; saveM(); drawFu(); });
          drawFu();
          return [x.name,x.portions,n,sel,tm,fu]; }));
        d.machines.forEach(function(x){
          mt.appendChild(el("details",{style:"margin-top:6px"},[el("summary",{},[x.name+" — "+L("что перерабатываем")]),
            table([L("Загрузить"),L("Получим"),L("Порций")],x.lines,function(l){
              return [itemBtn(l.material_id,l.material,l.material_n,goBook),itemBtn(l.product_id,l.product,l.product_n,goBook),l.portions]; })])); });
        k.push(el("div",{class:"muted small",style:"margin-top:10px"},[L("Станок делает 1 порцию за ")+d.tick_s+L(" с и берёт не больше 1 топлива за это время. В скобках — энергия топлива.")]));
        k.push(mt); k.push(tot); drawTot();
      }
      if(d.intermediate.length) k.push(el("details",{style:"margin-top:10px"},[el("summary",{},[L("Промежуточное")]),
        table([L("Предмет"),L("Нужно"),L("Крафтов"),L("Где")],d.intermediate,function(r){ return [itemCell(r),r.need,r.crafts||"",r.via]; })]));
      if(d.techs.length){ k.push(el("h3",{style:"margin-top:14px"},[L("Технологии")]));
        k.push(table([L("Технология"),L("У меня")],d.techs,function(x){ return [x.label, x.known? el("span",{class:"pill ok"},[L("изучено")])
          : el("span",{class:"pill warn"},[L("нет · ещё ")+x.missing_chain+L(" шаг(ов), ~")+x.missing_h+L(" ч")])]; })); }
      out.appendChild(card("",k));
    });
  }
  m.appendChild(card(L("Калькулятор крафта"),[dl,list,el("div",{class:"row"},[
    el("button",{type:"button",onclick:function(){ addRow().inp.focus(); }},[L("+ Добавить")]),
    el("button",{class:"pri",type:"button",onclick:calc},[L("Посчитать")])]),out]));
  var saved=[]; try{ saved=JSON.parse(localStorage.getItem("swp_craft_list")||"[]")||[]; }catch(e){}
  var go=""; try{ go=localStorage.getItem("swp_craft_go")||""; localStorage.removeItem("swp_craft_go"); }catch(e){}
  if(go){ addRow(go,1); save(); calc(); }
  else if(saved.length) saved.forEach(function(x){ addRow(x[0],x[1]); });
  else addRow();
}

// ---------------------------------------------------------------- рынок
function fmtItems(a){ return (a||[]).map(function(x){ return x.name+" ×"+x.count; }).join(", ")||"—"; }
function itemsEl(a){ if(!a||!a.length) return "—";
  return el("span",{style:"display:inline-flex;flex-wrap:wrap;gap:4px 10px"},a.map(function(x){ return withIco(x.name,x.name+" ×"+x.count,18); })); }
function median(a){ a=a.slice().sort(function(x,y){ return x-y; }); var n=a.length; return n? (n%2? a[(n-1)/2] : (a[n/2-1]+a[n/2])/2) : null; }
function num(v){ return v==null? "" : (v>=100? Math.round(v).toLocaleString(LOC) : String(Math.round(v*100)/100)); }
// курс простого лота: «N валюты за 1 шт», а если товар дешёвый — «1 валюты = N шт»
function rate(o){ if(o.unit==null||!o.unit||o.give.length!==1||o.want.length!==1) return "";
  return o.unit>=1? num(o.unit)+" "+o.want[0].name+L(" за 1") : "1 "+o.want[0].name+" = "+num(1/o.unit)+L(" шт"); }
function tabMarket(m){
  var q=el("input",{placeholder:L("Предмет, например: Железный слиток"),style:"min-width:260px;flex:1"});
  var mode=el("select",{},[el("option",{value:"give"},[L("продают")]),el("option",{value:"want"},[L("просят взамен")]),el("option",{value:"any"},[L("везде")])]);
  var info=el("div",{class:"muted small",style:"margin-top:6px"}), sum=el("div"), list=el("div"), data=null;
  try{ q.value=localStorage.getItem("swp_mq")||""; }catch(e){}
  function has(arr,t){ return (arr||[]).some(function(x){ return x.name.toLowerCase().indexOf(t)>=0; }); }
  function draw(){
    sum.innerHTML=""; list.innerHTML=""; if(!data) return;
    try{ localStorage.setItem("swp_mq",q.value); }catch(e){}
    var t=q.value.trim().toLowerCase(), md=mode.value;
    var rows=data.offers.filter(function(o){ if(!t) return true;
      return md==="give"? has(o.give,t) : md==="want"? has(o.want,t) : (has(o.give,t)||has(o.want,t)); });
    if(t){  // сводка цен по искомому предмету: простые лоты «1 товар за 1 вид оплаты»
      var g={}; rows.forEach(function(o){ if(o.unit==null||!o.unit||o.give.length!==1||o.want.length!==1) return;
        var gv=o.give[0], wn=o.want[0], r;
        if(gv.name.toLowerCase().indexOf(t)>=0) r={item:gv.name, cur:wn.name, p:wn.count/gv.count, side:L("продают")};
        else if(wn.name.toLowerCase().indexOf(t)>=0) r={item:wn.name, cur:gv.name, p:gv.count/wn.count, side:L("покупают")};
        else return;
        var k=r.side+"|"+r.item+"|"+r.cur; (g[k]=g[k]||{item:r.item,cur:r.cur,side:r.side,u:[]}).u.push(r.p); });
      var ps=Object.keys(g).map(function(k){ return g[k]; }).sort(function(a,b){ return b.u.length-a.u.length; });
      if(ps.length) sum.appendChild(card(L("Цена за 1 шт"),[table([L("Товар"),L("Сделка"),L("Платят"),L("Мин"),L("Медиана"),L("Макс"),L("Лотов")],ps,function(x){
        return [withIco(x.item,x.item,18),x.side,withIco(x.cur,x.cur,18),num(Math.min.apply(null,x.u)),num(median(x.u)),num(Math.max.apply(null,x.u)),x.u.length]; })]));
    }
    rows.sort(function(a,b){ return (a.unit==null)-(b.unit==null) || (a.unit||0)-(b.unit||0); });
    var shown=rows.slice(0,300);
    list.appendChild(card(L("Предложения (")+rows.length+(rows.length>shown.length?L(", показаны первые ")+shown.length:"")+")",[
      rows.length? el("div",{class:"scroll",style:"max-height:600px"},[table([L("Отдаёт"),L("Просит"),L("Курс"),L("Продавец"),L("Где")],shown,function(o){
        return [itemsEl(o.give),itemsEl(o.want),rate(o),
          el("span",{},[o.owner+(o.clan?" ["+o.clan+"]":""), o.mine? el("span",{class:"pill ok",style:"margin-left:6px"},[L("моё")]):null]), o.where]; })])
      : el("div",{class:"muted"},[t? L("ничего не нашлось") : L("предложений нет")])]));
  }
  function fetchM(){
    api("/api/market").then(function(d){
      if(S.tab!=="market") return;
      if(d.pending){ info.textContent=L("Собираю предложения со всех карт — страница обновится сама")+(d.elapsed? " · "+timeText(d.elapsed,d.left) : "…");
        setTimeout(fetchM,2000); return; }
      data=d; info.textContent=L("Обновлено ")+(d.age_s<90? L("только что") : Math.round(d.age_s/60)+L(" мин назад"))+L(" · всего предложений: ")+d.offers.length
        +(d.refreshing? L(" · обновляю в фоне…") : ""); draw();
    }).catch(function(e){ info.textContent=""; list.innerHTML=""; list.appendChild(errBox(e)); });
  }
  var tmr; q.addEventListener("input",function(){ clearTimeout(tmr); tmr=setTimeout(draw,200); }); mode.addEventListener("change",draw);
  m.appendChild(card(L("Рынок"),[el("div",{class:"row"},[q,mode]),info,
    el("div",{class:"muted small"},[L("Терминалы игроков и магазины на картах. Курс и цены — только для простых лотов «один товар за одну валюту»; сводка цен появляется при поиске.")])]));
  var own=el("div"); m.insertBefore(own, m.firstChild);
  api("/api/my-trade").then(function(d){ if(d.pending||(!d.terminals.length&&!d.shops.length&&!d.offers.length)) return;
    var k=[];
    d.terminals.forEach(function(t){ k.push(el("div",{style:"margin-bottom:8px"},[el("b",{},[L("Терминал")]),
      el("span",{class:"muted"},[L("  · лотов ")+t.lots+L(" · продаж ")+t.sales+(t.idle_h!=null?L(" · не заходил ")+t.idle_h+L(" ч"):"")]),
      el("div",{class:"small"},[L("На складе терминала: "),itemsEl(t.storage)])])); });
    d.shops.forEach(function(sh){ k.push(el("div",{style:"margin-bottom:8px"},[el("b",{},[L("Магазин · ")+sh.where]),
      el("span",{class:"muted"},[L("  · слотов ")+sh.slots+L(" · продаж ")+sh.sales]),
      el("div",{class:"small"},[L("Выручка: "),itemsEl(sh.storage)])])); });
    if(d.offers.length) k.push(el("div",{class:"scroll",style:"max-height:260px"},[table([L("Отдаю"),L("Прошу"),L("Курс"),L("Где")],d.offers,function(o){ return [itemsEl(o.give),itemsEl(o.want),rate(o),o.where]; })]));
    own.appendChild(card(L("Моя торговля"),k));
  }).catch(function(){});
  m.appendChild(sum); m.appendChild(list); fetchM();
}

// ---------------------------------------------------------------- карта своих участков
function tabMap(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/my-maps",function(d){
    if(!d.maps.length){ box.appendChild(card(L("Карта"),[el("div",{class:"muted"},[L("У вас пока нет участков.")])])); return; }
    var sel=el("select",{}), zoom=6, rot=315, cur=null, sc=1;
    try{ var r0=parseInt(localStorage.getItem("swp_rot")); if(!isNaN(r0)) rot=r0; }catch(e){}
    d.maps.forEach(function(x,i){ sel.appendChild(el("option",{value:i},[x.name+L(" · участков: ")+x.territories.length+(x.here?L(" · вы здесь"):"")])); });
    // как в админке: картинка поворачивается целиком (вместе с метками) внутри
    // «сцены» размером с диагональ, чтобы повёрнутые углы не обрезались
    var img=el("img",{alt:"",style:"display:block;image-rendering:pixelated;max-width:none;width:100%;height:100%"});
    var layer=el("div",{style:"position:absolute;left:50%;top:50%;transform-origin:50% 50%"},[img]);
    var stage=el("div",{style:"position:relative;margin:auto;flex:none"},[layer]);
    // flex + margin:auto: сцена меньше окна — по центру, больше — обычная прокрутка без обрезки краёв
    var view=el("div",{style:"position:relative;display:flex;overflow:auto;height:70vh;border:1px solid var(--line);border-radius:8px;background:rgb(22,25,31)"},[stage]);
    var tlist=el("div"), zl=el("span",{class:"muted small"}), rl=el("span",{class:"muted small"}), st=el("span",{class:"muted small"});
    function dims(){ return {W:img.naturalWidth*zoom, H:img.naturalHeight*zoom}; }
    function place(){
      if(!img.naturalWidth) return;
      sc=img.naturalWidth/cur.w; var z=dims(), diag=Math.ceil(Math.sqrt(z.W*z.W+z.H*z.H));
      stage.style.width=diag+"px"; stage.style.height=diag+"px";
      layer.style.width=z.W+"px"; layer.style.height=z.H+"px";
      layer.style.transform="translate(-50%,-50%) rotate("+rot+"deg)";
      zl.textContent="×"+zoom; rl.textContent=(((rot%360)+360)%360)+"°";
      [].slice.call(layer.querySelectorAll(".mk")).forEach(function(e){ e.remove(); });
      var k=sc*zoom;
      cur.territories.forEach(function(t){ layer.appendChild(el("div",{class:"mk",title:L("мой участок ")+t.x+", "+t.y,
        style:"position:absolute;left:"+(t.x*8*k)+"px;top:"+((cur.h-t.y*8-8)*k)+"px;width:"+(8*k)+"px;height:"+(8*k)+"px;"
          +"background:rgba(80,255,120,.25);outline:2px solid #3fff7a;box-sizing:border-box"})); });
      if(d.me.map===cur.map && d.me.x!=null) layer.appendChild(el("div",{class:"mk",title:L("вы здесь"),
        style:"position:absolute;left:"+(d.me.x*k-6)+"px;top:"+((cur.h-d.me.y)*k-6)+"px;width:12px;height:12px;border-radius:50%;background:#ff3b30;border:2px solid #fff;box-shadow:0 0 4px #000"}));
    }
    // клетка игры -> точка в «сцене» с учётом поворота (ось Y картинки — вверх, как в игре)
    function toStage(x,y){ var k=sc*zoom, z=dims(), px=x*k-z.W/2, py=(cur.h-y)*k-z.H/2, a=rot*Math.PI/180,
        c=Math.cos(a), s=Math.sin(a), diag=stage.offsetWidth;
      return {x:diag/2+px*c-py*s, y:diag/2+px*s+py*c}; }
    function fromStage(sx,sy){ var k=sc*zoom, z=dims(), diag=stage.offsetWidth, a=-rot*Math.PI/180, c=Math.cos(a), s=Math.sin(a),
        dx=sx-diag/2, dy=sy-diag/2, px=dx*c-dy*s, py=dx*s+dy*c;
      return {x:(px+z.W/2)/k, y:cur.h-(py+z.H/2)/k}; }
    // координаты прокрутки окна -> сцены: сцена может стоять с отступом (центрирование)
    function focus(x,y){ var p=toStage(x,y); view.scrollLeft=stage.offsetLeft+p.x-view.clientWidth/2; view.scrollTop=stage.offsetTop+p.y-view.clientHeight/2; }
    function center(){ return fromStage(view.scrollLeft+view.clientWidth/2-stage.offsetLeft, view.scrollTop+view.clientHeight/2-stage.offsetTop); }
    function focusMine(){ if(d.me.map===cur.map && d.me.x!=null) return focus(d.me.x,d.me.y);
      var t=cur.territories; if(t.length){ var cx=0,cy=0; t.forEach(function(p){ cx+=p.x*8+4; cy+=p.y*8+4; }); return focus(cx/t.length,cy/t.length); }
      focus(cur.w/2,cur.h/2); }      // ни меня, ни участков (только бывал) — центр карты
    function keep(fn){ var c=center(); fn(); place(); focus(c.x,c.y); }
    function show(){
      cur=d.maps[+sel.value]; st.textContent=L("загрузка карты…"); img.removeAttribute("src");
      img.onload=function(){ st.textContent=""; place(); focusMine(); };
      img.onerror=function(){ st.textContent=L("карта не загрузилась"); };
      var want=cur.map;     // картинку сначала готовим с ходом расчёта, потом PNG приходит сразу
      api("/api/my-map-ready?map="+want,undefined,function(j){ if(cur.map===want) st.textContent=stageText(j)+" · "+timeText(j.elapsed,j.left); })
        .then(function(r){ if(cur.map===want) img.src="/api/my-map-image?map="+want; })
        .catch(function(e){ if(cur.map===want) st.textContent=errText(e); });
      tlist.innerHTML="";
      if(cur.territories.length) tlist.appendChild(card(L("Участки на этой карте (")+cur.territories.length+")",[el("div",{class:"scroll",style:"max-height:260px"},[
        table(["#",L("Участок (X, Y)"),L("Клетки"),""],cur.territories,function(t){ return [cur.territories.indexOf(t)+1, t.x+", "+t.y,
          (t.x*8)+"–"+(t.x*8+7)+", "+(t.y*8)+"–"+(t.y*8+7), el("button",{onclick:function(){ focus(t.x*8+4,t.y*8+4); view.scrollIntoView({block:"nearest"}); }},[L("показать")])]; })])]));
    }
    function setRot(v){ keep(function(){ rot=v; try{ localStorage.setItem("swp_rot",String(rot)); }catch(e){} }); }
    // протяжка как в админке: тащим зажатой ЛКМ (или пальцем), колесо — масштаб под курсором
    img.draggable=false; view.style.cursor="grab"; view.style.touchAction="none"; view.style.userSelect="none";
    var drag=null;
    view.addEventListener("pointerdown",function(e){ if(e.button!==0) return;
      drag={x:e.clientX,y:e.clientY,l:view.scrollLeft,t:view.scrollTop}; view.setPointerCapture(e.pointerId);
      view.style.cursor="grabbing"; e.preventDefault(); });
    view.addEventListener("pointermove",function(e){ if(!drag) return;
      view.scrollLeft=drag.l-(e.clientX-drag.x); view.scrollTop=drag.t-(e.clientY-drag.y); });
    function endDrag(){ drag=null; view.style.cursor="grab"; }
    view.addEventListener("pointerup",endDrag); view.addEventListener("pointercancel",endDrag);
    view.addEventListener("wheel",function(e){
      if(!img.naturalWidth) return; e.preventDefault();
      var nz=Math.max(1,Math.min(16,zoom+(e.deltaY<0?1:-1))); if(nz===zoom) return;
      var r=view.getBoundingClientRect(), ox=e.clientX-r.left, oy=e.clientY-r.top;
      var c=fromStage(view.scrollLeft+ox-stage.offsetLeft, view.scrollTop+oy-stage.offsetTop);   // клетка под курсором остаётся под курсором
      zoom=nz; place(); var p=toStage(c.x,c.y); view.scrollLeft=stage.offsetLeft+p.x-ox; view.scrollTop=stage.offsetTop+p.y-oy;
    },{passive:false});
    sel.addEventListener("change",show);
    box.appendChild(card(L("Мои участки на карте"),[el("div",{class:"row",style:"margin-bottom:8px"},[sel,
      el("button",{title:L("повернуть против часовой на 45°"),onclick:function(){ setRot(rot-45); }},["↺"]), rl,
      el("button",{title:L("повернуть по часовой на 45°"),onclick:function(){ setRot(rot+45); }},["↻"]),
      el("button",{onclick:function(){ keep(function(){ zoom=Math.max(1,zoom-1); }); }},["−"]), zl,
      el("button",{onclick:function(){ keep(function(){ zoom=Math.min(16,zoom+1); }); }},["+"]),
      el("button",{onclick:focusMine},[L("ко мне")]), st]),
      el("div",{class:"muted small",style:"margin-bottom:6px"},[L("Видно ")+d.fog_radius+L(" клеток вокруг вас и вокруг ваших участков — остальное скрыто туманом. Зелёные квадраты — ваши участки, красная точка — вы. Карту можно тащить мышью, колесо — масштаб.")]), view]));
    box.appendChild(tlist); show();
  });
}

// ---------------------------------------------------------------- история
function tabHist(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/history",function(d){
    var s=function(k){ return d.points.map(function(p){ return {t:p.t,v:p[k]}; }).filter(function(p){ return p.v!=null; }); };
    box.appendChild(card(L("Моя история"),[el("div",{class:"muted small"},[d.since? L("Панель записывает снимок раз в час с ")+new Date(d.since*1000).toLocaleDateString(LOC)+L(" — графики будут расти со временем.")
      : L("Снимки ещё не делались — первый появится в течение часа.")])]));
    // друг под другом, каждый на всю ширину
    [[d.techs,L("Изучено технологий"),L("техов")],[s("level"),L("Уровень"),L("уровень")],[s("rating"),L("Рейтинг"),L("рейтинг")],
     [s("play_h"),L("Наиграно"),L("часов")],[s("research_h"),L("Вложено в исследования"),L("часов")]].forEach(function(c){
      box.appendChild(card("",[chart(c[0],{title:c[1],y:c[2],x:L("дата"),wide:true})])); });
  });
}

// ---------------------------------------------------------------- справочник
function tabBook(m){
  var inp=el("input",{list:"bk-dl",placeholder:L("Предмет"),style:"min-width:260px;flex:1"}), dl=el("datalist",{id:"bk-dl"}), out=el("div"), byName={};
  function open(id){ try{ localStorage.setItem("swp_book",id); }catch(e){}
    load(out,"/api/handbook?item="+encodeURIComponent(id),function(d){
      if(!d.ok){ out.appendChild(errBox(d)); return; }
      inp.value=d.name;
      function lnk(x,n){ return itemBtn(x.id,x.name,n,open); }
      var k=[];
      if(d.flags.length) k.push(el("div",{class:"chips",style:"margin-bottom:8px"},d.flags.map(function(f){ return el("span",{class:"chip"},[f]); })));
      if(d.stats.length) k.push(kv(d.stats));
      if(d.recipe){ var r=d.recipe;
        k.push(el("h3",{style:"margin-top:12px"},[L("Крафт")+(r.out>1?L(" (выходит ")+r.out+L(" шт)"):"")]));
        k.push(kv([[L("Нужно"),el("div",{class:"ibtns"},r.res.map(function(x){ return lnk(x,x.n); }))],[L("Где"),r.workbench||L("в руках")],[L("Время"),r.time+L(" с")],
          [L("Технология"),r.tech? el("span",{},[r.tech+" ", el("span",{class:"pill "+(r.tech_known?"ok":"warn")},[r.tech_known?L("изучена"):L("не изучена")])]) : L("не нужна")]])); }
      if(d.machine.length){ k.push(el("h3",{style:"margin-top:12px"},[L("Станок")]));
        k.push(table([L("Станок"),L("Из чего"),L("Энергия")],d.machine,function(x){ return [lnk({id:x.machine_id,name:x.machine}),lnk({id:x.from_id,name:x.from}),x.energy==null?"":x.energy]; })); }
      if(!d.recipe&&!d.machine.length) k.push(el("div",{class:"muted",style:"margin-top:10px"},[L("Не крафтится — добывается или находится в мире.")]));
      if(d.used_in.length){ k.push(el("h3",{style:"margin-top:12px"},[L("Используется в (")+d.used_in.length+")"]));
        k.push(el("div",{class:"ibtns scroll",style:"max-height:220px"},d.used_in.map(function(x){ return lnk(x); }))); }
      if(d.on_market) k.push(el("div",{class:"small",style:"margin-top:12px"},[L("На рынке: продают — ")+d.on_market.sell+L(" лот(ов), просят взамен — ")+d.on_market.buy]));
      // шапка карточки: крупная иконка, описание из игры и кнопки переходов
      var acts=el("div",{class:"row"},[
        (d.recipe||d.machine.length)? el("button",{onclick:function(){ goCraft(d.id); }},[L("Раскладка до сырья")]) : null,
        el("button",{onclick:function(){ try{ localStorage.setItem("swp_mq",d.name); }catch(_){} S.tab="market"; render(); window.scrollTo(0,0); }},[L("Искать на рынке")])]);
      k.unshift(el("div",{class:"row",style:"margin-bottom:10px;align-items:flex-start;gap:14px"},[ico(d.id,64),
        el("div",{style:"flex:1;min-width:200px"},[d.info? el("div",{style:"margin-bottom:8px"},[d.info]) : null, acts])]));
      out.appendChild(card(d.name,k));
    }); }
  api("/api/handbook").then(function(d){ (d.items||[]).forEach(function(it){ byName[it.name.toLowerCase()]=it.id; dl.appendChild(el("option",{value:it.name})); }); }).catch(function(){});
  inp.addEventListener("change",function(){ var id=byName[inp.value.trim().toLowerCase()]; if(id) open(id); });
  m.appendChild(card(L("Справочник предметов"),[el("div",{class:"row"},[inp,dl]),el("div",{class:"muted small",style:"margin-top:6px"},[L("Свойства, как получить, какая технология нужна и куда предмет идёт дальше.")])]));
  m.appendChild(out);
  var last=""; try{ last=localStorage.getItem("swp_book")||""; }catch(e){}
  if(last) open(last);
}

// ---------------------------------------------------------------- чат
// Как в мессенджере: новые снизу, при прокрутке вверх догружаются старые
// (?before=i), раз в 20 с подтягиваются новые (?after=i). Личные — список
// собеседников слева, переписка справа (на телефоне — по очереди).
var CH=[["global",L("Общий")],["global2",L("Английский")],["ru",L("Русский")],["clan",L("Клан")],["private",L("Личные")]];
function chatLog(url, opt){
  opt=opt||{};
  var box=el("div",{class:"chatlog"}), first=null, last=null, busy=false, done=false, tmr=null;
  var top=el("div",{class:"muted small",style:"text-align:center;padding:6px"},[""]);
  box.appendChild(top);
  function msgEl(r){
    return el("div",{class:"cmsg"+(r.out?" out":"")},[
      el("div",{class:"cmeta"},[opt.showNick===false? null : el("b",{},[r.nick]), r.to&&opt.showTo? el("span",{},[" → "+r.to]) : null, el("span",{class:"muted"},["  "+r.ts])]),
      el("div",{class:"ctext"},[r.text])]); }
  function load(q, place){
    if(busy) return; busy=true;
    return api(url+(url.indexOf("?")<0?"?":"&")+q).then(function(d){
      busy=false; if(S.tab!=="chat"||!box.isConnected&&place!=="init") return;
      var ms=d.messages||[];
      if(place==="older"){
        var h0=box.scrollHeight, frag=document.createDocumentFragment();
        ms.forEach(function(r){ frag.appendChild(msgEl(r)); });
        top.after(frag); box.scrollTop+=box.scrollHeight-h0;
      } else if(place==="newer"){
        var atBottom=box.scrollHeight-box.scrollTop-box.clientHeight<40;
        ms.forEach(function(r){ box.appendChild(msgEl(r)); });
        if(atBottom) box.scrollTop=box.scrollHeight;
      } else {
        ms.forEach(function(r){ box.appendChild(msgEl(r)); });
        setTimeout(function(){ box.scrollTop=box.scrollHeight; },0);
        if(!ms.length) top.textContent=L("сообщений нет");
      }
      if(ms.length){ first=first==null? ms[0].i : Math.min(first, ms[0].i);
                     last=last==null? ms[ms.length-1].i : Math.max(last, ms[ms.length-1].i); }
      if(place!=="newer"){ done=!d.more; if(ms.length||place==="older") top.textContent= done? L("это начало переписки") : L("прокрутите вверх — загружу ещё"); }
      if(opt.onTotal) opt.onTotal(d.total);
    }).catch(function(e){ busy=false; top.textContent=errText(e); });
  }
  box.addEventListener("scroll",function(){ if(box.scrollTop<80 && !done && first!=null) load("before="+first,"older"); });
  function poll(){ clearTimeout(tmr); tmr=setTimeout(function(){
      if(!box.isConnected||S.tab!=="chat") return;
      (last==null? load("","init") : load("after="+last,"newer")); poll(); },20000); }
  load("","init"); poll();
  return box;
}
function tabChat(m){
  var ch="global"; try{ ch=localStorage.getItem("swp_ch")||"global"; }catch(e){}
  if(!CH.some(function(c){ return c[0]===ch; })) ch="global";
  var bar=el("div",{class:"row"}), q=el("input",{placeholder:L("Поиск по нику или тексту"),style:"width:100%"}), out=el("div"), peer=null;
  function draw(){
    bar.innerHTML="";
    CH.forEach(function(c){ bar.appendChild(el("button",{class:ch===c[0]?"pri":"",onclick:function(){ ch=c[0]; peer=null; try{ localStorage.setItem("swp_ch",ch); }catch(e){} draw(); }},[c[1]])); });
    show();
  }
  function show(){
    out.innerHTML="";
    var qs=q.value.trim()? "&q="+encodeURIComponent(q.value.trim()) : "";
    var title=(CH.filter(function(c){ return c[0]===ch; })[0]||[,""])[1];
    if(ch!=="private"){
      var cnt=el("span",{class:"muted small"});
      out.appendChild(card("",[el("div",{class:"row",style:"justify-content:space-between;margin-bottom:6px"},[el("b",{},[title]),cnt]),
        ch==="clan"? el("div",{class:"muted small",style:"margin-bottom:6px"},[L("Сообщения нынешних участников вашего клана.")]) : null,
        chatLog("/api/chat?ch="+ch+qs,{onTotal:function(n){ cnt.textContent=L("сообщений: ")+n; }})]));
      return;
    }
    // личные: беседы + переписка
    var list=el("div",{class:"convlist"}), pane=el("div",{class:"convpane"});
    var wrap=el("div",{class:"conv"+(peer?" open":"")},[list,pane]);
    out.appendChild(card("",[el("div",{class:"muted small",style:"margin-bottom:8px"},[L("Только ваши личные сообщения — от вас и вам.")]), wrap]));
    list.appendChild(el("div",{class:"muted small"},[L("Загрузка…")]));
    api("/api/chat?ch=private"+qs).then(function(d){
      list.innerHTML="";
      if(!d.conversations.length){ list.appendChild(el("div",{class:"muted"},[L("сообщений нет")])); return; }
      d.conversations.forEach(function(c){
        list.appendChild(el("div",{class:"conv-it"+(peer===c.with?" on":""),onclick:function(){ peer=c.with; show(); }},[
          el("div",{class:"row",style:"justify-content:space-between"},[el("b",{},[c.with]), el("span",{class:"muted small"},[c.count])]),
          el("div",{class:"muted small ell"},[(c.last_out? L("вы: ") : "")+c.last_text]),
          el("div",{class:"muted small"},[c.last_ts])])); });
      if(!peer && window.innerWidth>700) { peer=d.conversations[0].with; show(); }
    }).catch(function(e){ list.innerHTML=""; list.appendChild(errBox(e)); });
    if(peer){
      pane.appendChild(el("div",{class:"row",style:"margin-bottom:6px"},[
        el("button",{class:"backbtn",onclick:function(){ peer=null; show(); }},["←"]), el("b",{},[peer])]));
      pane.appendChild(chatLog("/api/chat?ch=private&with="+encodeURIComponent(peer)+qs,{showNick:false}));
    } else pane.appendChild(el("div",{class:"muted",style:"padding:20px"},[L("Выберите собеседника слева.")]));
  }
  var qt; q.addEventListener("input",function(){ clearTimeout(qt); qt=setTimeout(show,400); });
  m.appendChild(card(L("Чат"),[bar,el("div",{style:"margin-top:8px"},[q]),el("div",{class:"muted small",style:"margin-top:6px"},[L("Только чтение. Прокрутите вверх, чтобы загрузить более старые сообщения; новые подгружаются раз в 20 секунд.")])]));
  m.appendChild(out); draw();
}

// ---------------------------------------------------------------- сундуки
function stationLabel(kind){
  return L(kind==="clan"? "Клановая станция" : "Личная станция");
}
function tabChests(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/my-chests",function(d){
    if(!d.maps.length){ box.appendChild(card(L("Мои сундуки"),[el("div",{class:"muted"},[L("Нет участков или доступных станций.")])])); return; }
    var q=el("input",{placeholder:L("Найти предмет в сундуках"),style:"width:100%"}), list=el("div");
    function draw(){
      list.innerHTML=""; var t=q.value.trim().toLowerCase(), tot={};
      d.maps.forEach(function(mp){
        var rows=mp.containers.filter(function(c){ return !t || c.items.some(function(x){ return x.name.toLowerCase().indexOf(t)>=0; }); });
        rows.forEach(function(c){ c.items.forEach(function(x){ var k=x.name; tot[k]=tot[k]||{id:x.id,name:x.name,n:0}; tot[k].n+=x.count; }); });
        var body= rows.length? el("div",{class:"scroll",style:"max-height:520px"},[table([L("Что"),L("Где (X, Y)"),L("Лежит")],rows,function(c){
            return [withIco(c.block,c.what,24), c.x+", "+c.y, el("div",{class:"ibtns"},c.items.map(function(x){ return itemBtn(x.id,x.name,x.count,goBook,L("Открыть в справочнике")); }))]; })])
          : el("div",{class:"muted"},[t? L("ничего не нашлось") : L("пусто")]);
        var title=mp.station? stationLabel(mp.station)+" · "+mp.name : mp.name+" · "+L("участков: ")+mp.territories;
        list.appendChild(card(title+" · "+L("хранилищ: ")+mp.containers.length,[body]));
      });
      var all=Object.keys(tot).map(function(k){ return tot[k]; }).sort(function(a,b){ return b.n-a.n; });
      if(all.length) list.insertBefore(card(L("Всего в хранилищах"),[el("div",{class:"ibtns"},all.map(function(x){ return itemBtn(x.id,x.name,x.n,goBook,L("Открыть в справочнике")); }))]), list.firstChild);
    }
    var tm; q.addEventListener("input",function(){ clearTimeout(tm); tm=setTimeout(draw,200); });
    box.appendChild(card(L("Мои сундуки"),[q, el("div",{class:"muted small",style:"margin-top:6px"},[L("Хранилища и предметы на земле на ваших участках, личных и клановых станциях.")])]));
    box.appendChild(list); draw();
  });
}

// ---------------------------------------------------------------- где лежит?
function tabWhere(m){
  var q=el("input",{placeholder:L("Что ищем? Например: уголь"),style:"width:100%"}), list=el("div");
  try{ q.value=localStorage.getItem("swp_wq")||""; }catch(e){}
  m.appendChild(card(L("Где лежит?"),[q, el("div",{class:"muted small",style:"margin-top:6px"},
    [L("Поиск по инвентарю, складу, сундукам на участках и станциях, торговым складам и трюмам. Пусто — показать всё.")])]));
  m.appendChild(list);
  var KIND={carry:L("С собой"),stash:L("Склад персонажа"),terminal:L("Склад торгового терминала")};
  function run(){
    try{ localStorage.setItem("swp_wq",q.value); }catch(e){}
    load(list,"/api/where?q="+encodeURIComponent(q.value.trim()),function(d){
      if(!d.places.length){ list.appendChild(card("",[el("div",{class:"muted"},[q.value.trim()? L("Не нашлось ни в одном вашем хранилище.") : L("Пока ничего нет.")])])); return; }
      list.appendChild(card(L("Итого")+" · "+d.total.length,[el("div",{class:"ibtns"},d.total.map(function(x){
        return itemBtn(x.id,x.name,x.count,goBook,L("Открыть в справочнике")); }))]));
      list.appendChild(card(L("Где именно"),[el("div",{class:"scroll",style:"max-height:70vh"},[table([L("Где"),L("Что")],d.places,function(p){
        var where=p.station? stationLabel(p.station)+" · "+p.where : KIND[p.kind]||p.where;
        return [where, el("div",{class:"ibtns"},p.items.map(function(x){ return itemBtn(x.id,x.name,x.count,goBook,L("Открыть в справочнике")); }))]; })])]));
      if(d.market_pending) list.appendChild(el("div",{class:"muted small"},[L("Склад терминала появится через пару минут — идёт сбор данных рынка.")]));
    });
  }
  var tm; q.addEventListener("input",function(){ clearTimeout(tm); tm=setTimeout(run,500); });
  run();
}

// ---------------------------------------------------------------- мои корабли
function tabShips(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/my-ships",function(d){
    if(!d.ships.length && !d.stations.length) return;       // во вкладке «Космос» — просто ничего не добавляем
    d.ships.forEach(function(s){ box.appendChild(card(s.model+" #"+s.id,[kv([
      [L("Где"), s.near? L("рядом: ")+s.near+" · "+num(s.near_dist)+L(" ед.") : L("в пути, вдали от объектов системы")],
      [L("Координаты"), s.x+", "+s.y+(s.star!=null? " · "+L("система ")+(s.star_name? s.star_name : "#"+s.star) : "")],
      [L("Движется"), s.moving? L("да")+(s.speed? " · "+L("скорость ")+num(s.speed) : "") : L("нет")],
      [L("Прочность"), s.health!=null? num(s.health) : ""],
      [L("На борту"), s.crew!=null? String(s.crew) : ""]]),
      el("h3",{style:"margin-top:12px"},[L("Трюм")]),
      s.cargo.length? el("div",{class:"ibtns"},s.cargo.map(function(x){ return itemBtn(x.id,x.name,x.count,goBook,L("Открыть в справочнике")); }))
        : el("div",{class:"muted"},[L("пусто")])])); });
    if(d.stations.length) box.appendChild(card(L("Мои станции"),[table([L("Название"),L("Система"),L("Координаты"),L("Размер"),L("Клан")],d.stations,function(s){
      return [s.name||("#"+s.id), s.star!=null? "#"+s.star : "", s.x+", "+s.y, s.size||"", s.clan||"—"]; })]));
    box.appendChild(el("div",{class:"muted small"},[L("Позиции — на момент последнего сохранения мира сервером.")]));
  });
}

// ---------------------------------------------------------------- мои планеты в космосе
function tabSpace(m){
  var box=el("div"); m.appendChild(box);
  box.appendChild(loader());
  spaceCard(box);
  var gal=el("div"); m.insertBefore(gal, box); galaxyCard(gal);
}
function spaceCard(box){
  api("/api/my-space",undefined,boxProg(box)).then(function(d){
    box.innerHTML="";
    if(!d.ok){ box.appendChild(errBox(d)); return; }
    if(!d.systems.length && !d.unknown.length){ box.appendChild(card(L("Космос"),[el("div",{class:"muted"},[L("Вы пока не садились на планеты, у вас нет участков и кораблей в космосе.")])])); return; }
    var kids=[el("div",{class:"muted small",style:"margin-bottom:8px"},[L("Планеты, спутники и астероиды, где у вас есть участки или куда вы садились, которыми с вами поделились, и ваши корабли. Звезда — в центре. Корабли далеко от звезды — стрелкой на краю схемы. «Доступ» — поделиться планетой с друзьями, всеми или выбранными игроками; 💬 — комментарии к планете.")])];
    d.systems.forEach(function(sy){
      var tbl=table([L("Объект"),L("Тип"),L("Участков"),L("Координаты"),L("От звезды"),L("Доступ"),""],sy.objects,function(o){
        return [o.name, L(o.kind_ru)+(o.parent? " "+L("планеты")+" "+o.parent.name : ""),
          o.claims? String(o.claims) : o.own? el("span",{class:"muted"},[L("бывали")]) : el("span",{class:"muted"},[L("поделились: ")+(o.shared_by||[]).join(", ")]),
          Math.round(o.x)+", "+Math.round(o.y), num(o.dist)+L(" ед."),
          o.own? (function(){ var b=el("button",{style:"padding:2px 8px;white-space:nowrap",onclick:function(){ shareDlg(o,function(){ b.textContent=shareLabel(o.my_share); }); }},[shareLabel(o.my_share)]); return b; })()
            : el("span",{class:"muted small"},["—"]),
          pchatBtn(o)]; });
      kids.push(el("div",{id:"sys-"+sy.star,style:"margin-bottom:12px;scroll-margin-top:70px"},[
        el("div",{class:"small",style:"margin-bottom:6px"},[el("b",{},[L("Звёздная система ")+(sy.star_name? sy.star_name+" (#"+sy.star+")" : "#"+sy.star)])]),
        el("div",{class:"row",style:"align-items:flex-start;gap:16px"},[el("div",{style:"flex:1;min-width:260px;max-width:620px"},spaceMap(sy)),
          el("div",{style:"flex:1;min-width:240px"},[sy.objects.length? tbl : el("div",{class:"muted small"},[L("В этой системе вы не садились и участков нет — только корабли.")])])])]));
    });
    if(d.unknown.length) kids.push(el("div",{class:"muted small"},[L("Участки в других системах (без схемы): ")+d.unknown.map(function(u){ return L("карта ")+u.map+" · "+u.claims; }).join(", ")]));
    box.appendChild(card(L("Космос: мои планеты и корабли"),kids));
  }).catch(function(e){ box.innerHTML=""; box.appendChild(errBox(e)); });
}
// Карта с масштабом колёсиком к курсору, сдвигом мышью и сбросом двойным кликом. Координаты игры (y вверх),
// значки и подписи — «маркеры» с обратным масштабом: на экране всегда одного размера.
function panZoom(R, cx, cy, aspect){
  cx=cx||0; cy=cy||0; aspect=aspect||1;          // aspect = ширина/высота области (галактика — широкая)
  var vb0={x:cx-R*aspect,y:-cy-R,w:2*R*aspect}, vb={x:vb0.x,y:vb0.y,w:vb0.w}, markers=[];
  function vh(){ return vb.w/aspect; }
  var svg=svgEl("svg",{viewBox:vb.x+" "+vb.y+" "+vb.w+" "+vh(),
    style:"width:100%;height:auto;aspect-ratio:"+aspect+"/1;display:block;background:var(--panel2);border-radius:10px;cursor:grab;touch-action:none;user-select:none"});
  var layer=svgEl("g",{}); svg.appendChild(layer);
  var zl=el("span",{class:"muted small"},[]);
  function mk(x,y,kids,upd){ var g=svgEl("g",{},kids.filter(Boolean)); layer.appendChild(g); markers.push({g:g,x:x,y:-y,upd:upd}); return g; }
  function label(txt,dx,dy,anchor,color,size){ return svgEl("text",{x:dx,y:dy,"text-anchor":anchor||"start","font-size":size||"12",fill:color||"var(--fg)",
    stroke:"var(--panel2)","stroke-width":"3","paint-order":"stroke"},[txt]); }
  function redraw(){
    svg.setAttribute("viewBox",vb.x+" "+vb.y+" "+vb.w+" "+vh());
    var w=svg.getBoundingClientRect().width||520, sc=vb.w/w;
    markers.forEach(function(m){ m.g.setAttribute("transform","translate("+m.x+" "+m.y+") scale("+sc+")"); if(m.upd) m.upd(sc); });
    var z=vb0.w/vb.w; zl.textContent="×"+(z<10? z.toFixed(1) : Math.round(z));
  }
  function zoomAt(mx,my,f){ var nw=Math.min(4*vb0.w,Math.max(vb0.w/10000,vb.w*f)), k=nw/vb.w;
    vb.x=mx-(mx-vb.x)*k; vb.y=my-(my-vb.y)*k; vb.w=nw; redraw(); }
  function reset(){ vb={x:vb0.x,y:vb0.y,w:vb0.w}; redraw(); }
  function center(x,y,w){ vb={x:x-w/2,y:-y-w/(2*aspect),w:w}; redraw(); }
  var drag=null, moved=false;
  svg.addEventListener("pointerdown",function(e){ drag={x:e.clientX,y:e.clientY,vx:vb.x,vy:vb.y}; moved=false; });
  svg.addEventListener("pointermove",function(e){ if(!drag) return; if(Math.abs(e.clientX-drag.x)+Math.abs(e.clientY-drag.y)>3){ moved=true; svg.style.cursor="grabbing";
      try{ svg.setPointerCapture(e.pointerId); }catch(_){} }
    if(!moved) return; var k=vb.w/(svg.getBoundingClientRect().width||1); vb.x=drag.vx-(e.clientX-drag.x)*k; vb.y=drag.vy-(e.clientY-drag.y)*k; redraw(); });
  function up(){ drag=null; svg.style.cursor="grab"; }
  svg.addEventListener("pointerup",up); svg.addEventListener("pointercancel",up);
  svg.addEventListener("wheel",function(e){ e.preventDefault(); var r=svg.getBoundingClientRect();
    zoomAt(vb.x+(e.clientX-r.left)/r.width*vb.w, vb.y+(e.clientY-r.top)/r.height*vh(), e.deltaY<0? 1/1.25 : 1.25); },{passive:false});
  svg.addEventListener("dblclick",reset);
  function ctr(f){ return function(){ zoomAt(vb.x+vb.w/2, vb.y+vh()/2, f); }; }
  var bar=el("div",{class:"row small",style:"gap:6px;margin:6px 0"},[
    el("button",{onclick:ctr(1/1.5),title:L("приблизить")},["+"]), el("button",{onclick:ctr(1.5),title:L("отдалить")},["−"]),
    el("button",{onclick:reset,title:L("сбросить")},["⟲"]), zl,
    el("span",{class:"muted small"},[L("колёсико — масштаб, мышью — двигать, двойной клик — сброс")])]);
  setTimeout(redraw,0);
  if(window.ResizeObserver) new ResizeObserver(function(){ redraw(); }).observe(svg);
  return {svg:svg, mk:mk, label:label, bar:bar, redraw:redraw, center:center, wasDrag:function(){ return moved; }};
}
function legendDot(css){ return el("span",{style:"display:inline-block;margin-right:6px;"+css}); }
// ---- планеты: «поделиться» и комментарии (мессенджер)
function overlay(){ var bg=el("div",{style:"position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:50;display:flex;align-items:center;justify-content:center;padding:16px"});
  bg.addEventListener("click",function(e){ if(e.target===bg) bg.close(); }); bg.close=function(){ bg.remove(); if(bg.onclose) bg.onclose(); };
  document.body.appendChild(bg); return bg; }
function shareLabel(sh){ if(!sh) return "🔒 "+L("только я");
  return sh.mode==="all"? "🌐 "+L("всем") : sh.mode==="friends"? "👥 "+L("друзьям") : "👤 "+L("игрокам: ")+(sh.to||[]).length; }
function shareDlg(o,done){
  var bg=overlay(), cur=(o.my_share&&o.my_share.mode)||"none";
  var nicks=el("textarea",{rows:3,placeholder:L("Ники через запятую или с новой строки"),style:"width:100%;margin-top:6px"});
  nicks.value=((o.my_share&&o.my_share.to)||[]).join(", ");
  var msg=el("div",{class:"msg err",style:"display:none;margin-top:8px"});
  var opts=[["none","🔒 "+L("Только я")],["friends","👥 "+L("Друзьям (список друзей в игре)")],["all","🌐 "+L("Всем игрокам")],["list","👤 "+L("Выбранным игрокам")]];
  var radios=el("div",{},opts.map(function(x){
    var r=el("input",{type:"radio",name:"shm",value:x[0]}); r.checked=x[0]===cur;
    r.addEventListener("change",function(){ cur=x[0]; nicks.style.display=cur==="list"?"":"none"; });
    return el("label",{style:"display:block;margin:4px 0;cursor:pointer"},[r," "+x[1]]); }));
  nicks.style.display=cur==="list"?"":"none";
  function save(){ msg.style.display="none";
    var to=nicks.value.split(/[,\n]/).map(function(x){ return x.trim(); }).filter(Boolean);
    api("/api/planet-share",{map:o.map,mode:cur,to:to}).then(function(){   // космос не перечитываем — только кнопку
        o.my_share= cur==="none"? null : {mode:cur,to:cur==="list"? to : []}; bg.close(); if(done) done(); })
      .catch(function(e){ msg.textContent=(e.error? L(e.error) : errText(e))+(e.unknown? ": "+e.unknown.join(", ") : ""); msg.style.display=""; }); }
  bg.appendChild(el("div",{class:"card",style:"max-width:420px;width:100%"},[
    el("h3",{},[L("Поделиться: ")+o.name]),
    el("p",{class:"muted small"},[L("Кому показать эту планету на карте космоса (название и координаты). Они смогут писать в её комментарии.")]),
    radios, nicks,
    el("div",{class:"row",style:"margin-top:10px"},[el("button",{class:"pri",onclick:save},[L("Сохранить")]), el("button",{onclick:function(){ bg.close(); }},[L("Отмена")])]), msg]));
}
function pcSeen(mp,v){ var d={}; try{ d=JSON.parse(localStorage.getItem("swp_pcseen")||"{}")||{}; }catch(e){}
  if(v===undefined) return d[mp]||0; d[mp]=v; try{ localStorage.setItem("swp_pcseen",JSON.stringify(d)); }catch(e){} }
function pchatBtn(o){
  var b=el("button",{style:"padding:2px 8px;white-space:nowrap",title:L("Комментарии к планете")});
  function draw(){ var c=o.chat||{n:0,last:0}, nw=c.last>pcSeen(o.map);
    b.textContent="💬 "+(c.n||"")+(nw? " •" : ""); b.style.borderColor=nw? "var(--acc)" : ""; }
  b.onclick=function(){ planetChat(o.map,o.name,function(n,last){ o.chat={n:n,last:last}; draw(); }); };   // без перечитывания космоса
  draw(); return b;
}
function planetChat(mp,name,onDone){
  var bg=overlay(), box=el("div",{class:"chatlog",style:"height:min(55vh,460px)"}), last=0, tmr=null, cnt=0;
  var inp=el("textarea",{rows:2,maxlength:500,placeholder:L("Сообщение… (Enter — отправить, Shift+Enter — новая строка)"),style:"flex:1;resize:vertical"});
  var msg=el("div",{class:"msg err",style:"display:none;margin-top:6px"});
  function add(ms){ var atB=box.scrollHeight-box.scrollTop-box.clientHeight<40;
    ms.forEach(function(r){ box.appendChild(el("div",{class:"cmsg"+(r.me?" out":"")},[
      el("div",{class:"cmeta"},[el("b",{},[r.nick]), el("span",{class:"muted"},["  "+new Date(r.ts*1000).toLocaleString()])]),
      el("div",{class:"ctext",style:"white-space:pre-wrap"},[r.text])])); last=Math.max(last,r.id); });
    if(ms.length){ pcSeen(mp,last); if(atB||ms.some(function(r){ return r.me; })) box.scrollTop=box.scrollHeight; } }
  function poll(first){ api("/api/planet-chat?map="+mp+"&after="+last).then(function(d){
      if(first && !d.messages.length) box.appendChild(el("div",{class:"muted small",style:"text-align:center;padding:10px"},[L("Комментариев пока нет — напишите первым.")]));
      cnt=d.total||cnt; add(d.messages); }).catch(function(e){ msg.textContent=errText(e); msg.style.display=""; }); }
  function send(){ var t=inp.value.trim(); if(!t) return; msg.style.display="none";
    api("/api/planet-chat",{map:mp,text:t}).then(function(){ inp.value=""; poll(); })
      .catch(function(e){ msg.textContent=e.error? L(e.error) : errText(e); msg.style.display=""; }); }
  inp.addEventListener("keydown",function(e){ if(e.key==="Enter" && !e.shiftKey){ e.preventDefault(); send(); } });
  bg.appendChild(el("div",{class:"card",style:"max-width:560px;width:100%"},[
    el("div",{class:"row",style:"justify-content:space-between;margin-bottom:6px"},[el("h3",{style:"margin:0"},["💬 "+name]), el("button",{onclick:function(){ bg.close(); }},["✕"])]),
    box, el("div",{class:"row",style:"margin-top:8px;align-items:stretch"},[inp, el("button",{class:"pri",onclick:send},[L("Отправить")])]), msg,
    el("div",{class:"muted small",style:"margin-top:6px"},[L("Видят все, кому видна эта планета: у кого там участки, кто там бывал и с кем ею поделились.")])]));
  poll(true); tmr=setInterval(poll,8000);
  bg.onclose=function(){ clearInterval(tmr); if(onDone) onDone(cnt,last); };
  inp.focus();
}
// Схема звёздной системы: мои планеты/спутники/астероиды и корабли.
function spaceMap(sy){
  var R=1; sy.objects.forEach(function(o){ R=Math.max(R,o.dist); }); sy.ships.forEach(function(s){ if(!s.far) R=Math.max(R,Math.hypot(s.x,s.y)); });
  R*=1.18;
  var pz=panZoom(R), mk=pz.mk, label=pz.label;
  mk(0,0,[svgEl("circle",{r:14,fill:"#f2c14e",opacity:"0.25"}), svgEl("circle",{r:7,fill:"#f2c14e"},[svgEl("title",{},[L("Звезда")+(sy.star_name? " "+sy.star_name : "")])]),
    sy.star_name? label(sy.star_name,0,26,"middle","var(--mut)") : null]);
  var own={}; sy.objects.forEach(function(o){ if(o.kind==="planet") own[o.name]=1; });
  var hasClaim=sy.objects.some(function(o){ return o.claims; }), hasVisit=sy.objects.some(function(o){ return !o.claims && o.own; }),
      hasShared=sy.objects.some(function(o){ return !o.own; });
  var parents={}; sy.objects.forEach(function(o){ if(o.parent && !own[o.parent.name]) parents[o.parent.name]=o.parent; });
  Object.keys(parents).forEach(function(nm){ var p=parents[nm];
    mk(p.x,p.y,[svgEl("circle",{r:7,fill:"var(--mut)",opacity:"0.55"},[svgEl("title",{},[p.name+" ("+L("планета")+") · "+Math.round(p.x)+", "+Math.round(p.y)])]),
      label(p.name,11,-9,"start","var(--mut)")]); });
  sy.objects.forEach(function(o){
    var r=o.kind==="planet"?8:o.kind==="satellite"?6:5;
    // с участками — закрашенный кружок и число участков; где только бывали — кольцо без числа
    // поделились (сам не был) — оранжевое пунктирное кольцо с ником
    var tip=svgEl("title",{},[o.name+" ("+L(o.kind_ru)+") · "+(o.claims? L("участков: ")+o.claims : o.own? L("вы здесь бывали, участков нет") : L("поделились: ")+(o.shared_by||[]).join(", "))+" · "+Math.round(o.x)+", "+Math.round(o.y)]);
    var dot=o.claims? svgEl("circle",{r:r,fill:"var(--s1)",stroke:"var(--panel2)","stroke-width":"2"},[tip])
      : o.own? svgEl("circle",{r:r-1,fill:"var(--panel2)",stroke:"var(--ok)","stroke-width":"2.5"},[tip])
      : svgEl("circle",{r:r-1,fill:"var(--panel2)",stroke:"var(--warn)","stroke-width":"2.5","stroke-dasharray":"3 2"},[tip]);
    var txt=o.claims? label(o.name+" · "+o.claims,r+5,4) : o.own? label(o.name,r+5,4,"start","var(--mut)")
      : label(o.name+" · "+L("от ")+(o.shared_by||[]).join(", "),r+5,4,"start","var(--warn)");
    if(!o.parent){ mk(o.x,o.y,[dot,txt]); return; }
    var dx=o.x-o.parent.x, dy=-(o.y-o.parent.y), dl=Math.hypot(dx,dy)||1, ux=dx/dl, uy=dy/dl;
    var line=svgEl("line",{x1:0,y1:0,stroke:"var(--mut)","stroke-width":"1",opacity:"0.6"}), inner=svgEl("g",{},[dot,txt]);
    mk(o.parent.x,o.parent.y,[line,inner],function(s){ var px=Math.max(22,dl/s);
      line.setAttribute("x2",ux*px); line.setAttribute("y2",uy*px); inner.setAttribute("transform","translate("+(ux*px)+" "+(uy*px)+")"); });
  });
  sy.ships.forEach(function(s){
    var tip=svgEl("title",{},[s.model+" #"+s.id+(s.near? " · "+L("рядом: ")+s.near : "")+(s.moving? " · "+L("в движении") : "")+" · "+Math.round(s.x)+", "+Math.round(s.y)]);
    if(s.far){
      var a=Math.atan2(s.y,s.x), deg=-a*180/Math.PI;
      mk(Math.cos(a)*R*0.9,Math.sin(a)*R*0.9,[svgEl("path",{d:"M10 0 L-6 -7 L-6 7 Z",fill:"var(--s2)",stroke:"var(--panel2)","stroke-width":"2",transform:"rotate("+deg+")"},[tip]),
        label(s.model+" · "+L("в пути"),0,20,"middle")]);
      return; }
    mk(s.x,s.y,[svgEl("path",{d:"M0 -7 L6 5 L-6 5 Z",fill:"var(--s2)",stroke:"var(--panel2)","stroke-width":"2"},[tip]), label(s.model,-9,17,"end","var(--s2)")]);
  });
  var legend=el("div",{class:"row small",style:"gap:14px;margin:4px 0 8px"},[
    el("span",{},[legendDot("width:10px;height:10px;border-radius:50%;background:#f2c14e"),L("звезда")]),
    hasClaim? el("span",{},[legendDot("width:10px;height:10px;border-radius:50%;background:var(--s1)"),L("мои планеты (число — участков)")]) : null,
    hasVisit? el("span",{},[legendDot("width:7px;height:7px;border-radius:50%;border:2.5px solid var(--ok)"),L("где бывали (без участков)")]) : null,
    hasShared? el("span",{},[legendDot("width:7px;height:7px;border-radius:50%;border:2.5px dashed var(--warn)"),L("поделились другие игроки")]) : null,
    sy.ships.length? el("span",{},[legendDot("width:0;height:0;border-left:6px solid transparent;border-right:6px solid transparent;border-bottom:11px solid var(--s2)"),L("мои корабли")]) : null]);
  return [pz.svg,pz.bar,legend];
}
// Карта галактики: все системы точками (без имён), мои — подсвечены и подписаны, клик — к схеме системы.
function galaxyCard(box){
  api("/api/galaxy").then(function(d){
    if(!d.ok || d.pending || !d.mine || !d.mine.length) return;
    // только открытые (с участками) системы; вид — вокруг них, не меньше 2000 ед. (кластер)
    var cx=0, cy=0; d.mine.forEach(function(m){ cx+=m.x; cy+=m.y; }); cx/=d.mine.length; cy/=d.mine.length;
    var R=1000; d.mine.forEach(function(m){ R=Math.max(R,Math.abs(m.x-cx)*1.3,Math.abs(m.y-cy)*1.3); });
    var GA=window.innerWidth<700? 1.3 : 2.2;       // на телефоне — почти квадрат
    var pz=panZoom(R,cx,cy,GA), mk=pz.mk, label=pz.label;
    d.mine.forEach(function(m){
      var nm=(m.name||("#"+m.star)), what=[m.claims? L("участков: ")+m.claims : "", m.visited? L("посещено объектов: ")+m.visited : "",
        m.shared? L("поделились объектами: ")+m.shared : "", m.ships? L("кораблей: ")+m.ships : ""].filter(Boolean).join(" · ");
      var tip=svgEl("title",{},[nm+" · "+what]);
      var g=mk(m.x,m.y, m.claims? [svgEl("circle",{r:10,fill:"var(--s1)",opacity:"0.25"}), svgEl("circle",{r:5,fill:"var(--s1)",stroke:"var(--panel2)","stroke-width":"2"},[tip]), label(nm,9,4)]
        : m.visited? [svgEl("circle",{r:5,fill:"var(--panel2)",stroke:"var(--ok)","stroke-width":"2.5"},[tip]), label(nm,9,4,"start","var(--mut)")]
        : [svgEl("circle",{r:5,fill:"var(--panel2)",stroke:"var(--warn)","stroke-width":"2.5","stroke-dasharray":"3 2"},[tip]), label(nm,9,4,"start","var(--warn)")]);
      g.style.cursor="pointer";
      g.addEventListener("click",function(){ if(pz.wasDrag()) return; var t=document.getElementById("sys-"+m.star); if(t) t.scrollIntoView({behavior:"smooth",block:"start"}); });
    });
    var legend=el("div",{class:"row small",style:"gap:14px;margin:4px 0 8px"},[
      el("span",{},[legendDot("width:10px;height:10px;border-radius:50%;background:var(--s1)"),L("мои системы (клик — к схеме)")]),
      d.mine.some(function(m){ return !m.claims && m.visited; })? el("span",{},[legendDot("width:7px;height:7px;border-radius:50%;border:2.5px solid var(--ok)"),L("где бывали (без участков)")]) : null,
      d.mine.some(function(m){ return !m.claims && !m.visited; })? el("span",{},[legendDot("width:7px;height:7px;border-radius:50%;border:2.5px dashed var(--warn)"),L("поделились другие игроки")]) : null]);
    var c=card(L("Галактика"),[el("div",{class:"muted small",style:"margin-bottom:6px"},[L("Карта открывается по мере того, как вы садитесь на планеты и ставите участки: здесь только системы, где вы бывали или где у вас есть участки.")]),
      pz.svg,pz.bar,legend]);
    box.insertBefore(c, box.firstChild);
  }).catch(function(){});
}

// ---------------------------------------------------------------- транспорт
function tabTransport(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/my-transport",function(d){
    if(d.inside) box.appendChild(el("div",{class:"msg",style:"margin-bottom:12px"},["🚀 "+L("Вы сейчас в транспорте: ")+d.inside.name+" · "+L(d.inside.where)]));
    function cargo(list){ return list&&list.length? el("div",{class:"ibtns"},list.map(function(x){ return itemBtn(x.id,x.name,x.count,goBook,L("Открыть в справочнике")); }))
      : el("span",{class:"muted"},[L("пусто")]); }
    var ST={flight:L("в полёте"), landed:L("на земле: "), parked:L("стоит рядом: "), open:L("в открытом космосе")};
    var gc=card(L("На планетах")+" · "+d.ground.length,[]);
    if(d.ground_pending) gc.appendChild(el("div",{class:"muted"},[L("Список появится через пару минут — идёт сбор данных по картам.")]));
    else if(!d.ground.length) gc.appendChild(el("div",{class:"muted"},[L("На планетах у вас нет ракет, машин и другого транспорта.")]));
    else gc.appendChild(el("div",{class:"scroll"},[table([L("Транспорт"),L("Где"),L("Энергия"),L("Прочность"),L("Трюм")],d.ground,function(v){
      return [withIco(v.slug,v.name,24), v.map_name+" · "+v.x+", "+v.y, num(v.energy), num(v.health), cargo(v.cargo)]; })]));
    box.appendChild(gc);
    var sc=card(L("В космосе")+" · "+d.ships.length,[]);
    if(!d.ships.length) sc.appendChild(el("div",{class:"muted"},[L("У вас нет ракет в космосе.")]));
    else{
      sc.appendChild(el("div",{class:"scroll"},[table([L("Транспорт"),L("Состояние"),L("Где"),L("Прочность"),L("На борту"),L("Трюм")],d.ships,function(s){
        var st=(s.status==="parked"||s.status==="landed")? ST[s.status]+s.near : ST[s.status];
        if(s.status==="landed") st=el("b",{},["🛬 "+st]);
        return [s.model+" #"+s.id, st, L("космос")+", "+(s.star_name||("#"+s.star))+" · "+s.x+", "+s.y, s.health!=null? num(s.health):"—",
          s.crew!=null? String(s.crew):"—", cargo(s.cargo)]; })]));
      sc.appendChild(el("div",{style:"margin-top:8px"},[el("button",{onclick:function(){ S.tab="space"; try{ localStorage.setItem("swp_tab","space"); }catch(e){} render(); window.scrollTo(0,0); }},["🪐 "+L("Показать на карте космоса")])]));
    }
    box.appendChild(sc);
    api("/api/my-ships").then(function(sd){ if(!sd.ok || !sd.stations.length) return;
      box.appendChild(card(L("Мои станции"),[table([L("Название"),L("Система"),L("Координаты"),L("Размер"),L("Клан")],sd.stations,function(s){
        return [s.name||("#"+s.id), s.star!=null? "#"+s.star : "", s.x+", "+s.y, s.size||"", s.clan||"—"]; })])); }).catch(function(){});
    box.appendChild(el("div",{class:"muted small"},[L("Позиции — на момент последнего сохранения мира сервером.")]));
  });
}

// ---------------------------------------------------------------- мой журнал
var JK={tech:L("Техи"),research:L("Исследование"),booster:L("Ускорители"),level:L("Уровни"),clan:L("Клан"),death:L("Смерти"),
  reward:L("Награды"),role:L("Роли"),land:L("Участки"),travel:L("Посадки"),session:L("Сессии")};
var JK_ICO={tech:"🔬",research:"🧪",booster:"⚡",level:"⭐",clan:"🛡",death:"💀",reward:"🏆",role:"🎖",land:"🏚",travel:"🛬",session:"🎮"};
function tabJournal(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/journal",function(d){
    var off={}; try{ off=JSON.parse(localStorage.getItem("swp_joff")||"{}")||{}; }catch(e){}
    if(off.session===undefined) off.session=true;      // сессий много — по умолчанию скрыты
    var chips=el("div",{class:"row",style:"margin-bottom:10px"}), list=el("div");
    function draw(){
      chips.innerHTML=""; list.innerHTML="";
      Object.keys(JK).forEach(function(k){ if(!d.kinds[k]) return;
        chips.appendChild(el("button",{class:off[k]?"":"pri",style:"padding:3px 10px",onclick:function(){
          off[k]=!off[k]; try{ localStorage.setItem("swp_joff",JSON.stringify(off)); }catch(e){} draw(); }},[JK_ICO[k]+" "+JK[k]+" · "+d.kinds[k]])); });
      var rows=d.events.filter(function(e){ return !off[e.kind]; });
      if(!rows.length){ list.appendChild(el("div",{class:"muted"},[L("Нет событий")])); return; }
      list.appendChild(el("div",{class:"scroll",style:"max-height:70vh"},[table([L("Когда"),L("Событие"),""],rows.slice(0,800),function(e){
        return [e.t? new Date(e.t*1000).toLocaleString(LOC,{day:"2-digit",month:"2-digit",year:"numeric",hour:"2-digit",minute:"2-digit"}) : "—",
          (JK_ICO[e.kind]||"")+" "+L(e.label), e.kind==="session"&&e.detail? e.detail+L(" мин") : e.detail]; })]));
    }
    box.appendChild(card(L("Мой журнал"),[el("div",{class:"muted small",style:"margin-bottom:8px"},
      [L("Ваши события из журналов сервера: изученные техи, ускорители, уровни, клан, смерти, награды, игровые сессии. Нажмите на категорию, чтобы скрыть или показать её.")]),chips,list]));
    draw();
  });
}

// ---------------------------------------------------------------- сезонный рейтинг — моё место
function ratingCard(box){
  api("/api/my-rating").then(function(d){
    if(!d.ok) return;
    var rows=[];
    if(d.place==null){ rows.push([L("Место"),L("в этом сезоне у вас пока нет очков")]);
      if(d.to_prize!=null) rows.push([L("До призового места ")+d.prize_places, num(d.to_prize)+L(" очков")]); }
    else{
      rows.push([L("Место"), el("b",{},[d.place+L(" из ")+d.of])]);
      rows.push([L("Очки сезона"), num(d.points)]);
      rows.push([L("Награда за это место"), d.reward? "+"+d.reward+L(" ускор.") : L("нет · награды получают места 1–")+d.prize_places]);
      if(d.to_next!=null) rows.push([L("До места ")+(d.place-1), num(d.to_next)+L(" очков")]);
      if(d.to_prize!=null) rows.push([L("До призового места ")+d.prize_places, num(d.to_prize)+L(" очков")]);
      if(d.ahead_by!=null) rows.push([L("Отрыв от места ")+(d.place+1), num(d.ahead_by)+L(" очков")]);
    }
    if(d.last_payout) rows.push([L("Последняя раздача наград"), d.last_payout]);
    if(d.rewards.length) rows.push([L("Мои награды"), d.rewards.slice(0,5).map(function(r){ return r.ts.split(" ")[0]+": +"+r.reward; }).join(", ")]);
    box.appendChild(card(L("Сезонный рейтинг — моё место"),[kv(rows)]));
  }).catch(function(){});
}

// ---------------------------------------------------------------- история цен рынка
function priceCard(){
  var body=el("div"), sel=el("select",{style:"min-width:260px;max-width:100%"}), ch=el("div");
  api("/api/price-history").then(function(d){
    if(!d.items.length){ body.appendChild(el("div",{class:"muted"},[L("Цены записываются раз в час — история появится, когда накопятся снимки рынка.")])); return; }
    sel.appendChild(el("option",{value:""},[L("— выберите предмет —")]));
    d.items.forEach(function(x){ sel.appendChild(el("option",{value:x.id},[x.name+" · "+num(x.median)+" × "+x.pay])); });
    body.appendChild(el("div",{class:"row"},[sel]));
    body.appendChild(el("div",{class:"muted small",style:"margin:6px 0"},[L("Цена за 1 шт. по предложениям на рынке, снимок раз в час. Снимков: ")+d.snapshots
      +(d.since? L(" · с ")+new Date(d.since*1000).toLocaleDateString(LOC) : "")]));
    body.appendChild(ch);
    function show(){
      ch.innerHTML=""; var id=sel.value; try{ localStorage.setItem("swp_ph",id); }catch(e){}
      if(!id) return;
      api("/api/price-history?id="+encodeURIComponent(id)).then(function(h){
        var s=h.series||[];
        ch.appendChild(el("div",{class:"row",style:"align-items:flex-start;gap:16px"},[
          chart(s.map(function(p){ return {t:p.t,v:p.median}; }),{title:L("Средняя (медианная) цена, ")+h.pay,y:h.pay,x:L("время")}),
          chart(s.map(function(p){ return {t:p.t,v:p.min}; }),{title:L("Самая низкая цена, ")+h.pay,y:h.pay,x:L("время")}),
          chart(s.map(function(p){ return {t:p.t,v:p.lots}; }),{title:L("Лотов на рынке"),y:L("лотов"),x:L("время"),zero:true})]));
        if(h.other_pays&&h.other_pays.length) ch.appendChild(el("div",{class:"muted small"},[L("Также продают за: ")+h.other_pays.join(", ")]));
      }).catch(function(e){ ch.appendChild(errBox(e)); });
    }
    sel.onchange=show;
    var last=""; try{ last=localStorage.getItem("swp_ph")||""; }catch(e){}
    if(last && d.items.some(function(x){ return x.id===last; })){ sel.value=last; show(); }
  }).catch(function(e){ body.appendChild(errBox(e)); });
  return card(L("История цен"),[body]);
}

// ---------------------------------------------------------------- клан
var CE={joined:L("вступил"),left:L("ушёл"),role:L("роль"),tech:L("клан-технология"),renamed:L("переименован"),slots:L("слоты"),created:L("создан"),disbanded:L("распущен")};
// Линейный график с осями: Y — 3 деления (мин/середина/макс), X — время.
function chart(pts,o){
  o=o||{}; var wide=o.wide && window.innerWidth>700;   // на телефоне широкий график стал бы мелким
  var W=wide?1100:520,H=wide?230:220,ML=44,R=10,T=10,B=34;
  var box=el("div",{style:"flex:1;min-width:260px"},[el("div",{class:"small muted"},[o.title||""])]);
  if(pts.length<2){ box.appendChild(el("div",{class:"muted small"},[pts.length? L("сейчас: ")+pts[0].v+L(" · график появится, когда накопятся данные") : L("мало данных")])); return box; }
  var t0=pts[0].t,t1=pts[pts.length-1].t,lo=Infinity,hi=-Infinity; pts.forEach(function(p){ lo=Math.min(lo,p.v); hi=Math.max(hi,p.v); });
  if(o.zero) lo=Math.min(0,lo);
  if(hi===lo){ hi+=1; if(!o.zero) lo-=1; }
  function X(t){ return ML+(W-ML-R)*(t-t0)/((t1-t0)||1); } function Y(v){ return T+(H-T-B)*(1-(v-lo)/(hi-lo)); }
  var fmt=function(v){ return Math.abs(v)>=1000? Math.round(v).toLocaleString(LOC) : String(Math.round(v*10)/10); };
  var kids=[];
  [lo,(lo+hi)/2,hi].forEach(function(v){ kids.push(svgEl("line",{x1:ML,x2:W-R,y1:Y(v),y2:Y(v),stroke:"var(--line)","stroke-dasharray":"3 3"}));
    kids.push(svgEl("text",{x:ML-6,y:Y(v)+4,"text-anchor":"end","font-size":"11",fill:"var(--mut)"},[fmt(v)])); });
  var span=t1-t0, n=4, prevLab=null;
  for(var i=0;i<=n;i++){ var t=t0+span*i/n, d=new Date(t*1000);
    var lab= span>2*86400? (d.getDate()+"."+String(d.getMonth()+1).padStart(2,"0")) : (String(d.getHours()).padStart(2,"0")+":"+String(d.getMinutes()).padStart(2,"0"));
    if(lab===prevLab) continue; prevLab=lab;
    kids.push(svgEl("line",{x1:X(t),x2:X(t),y1:H-B,y2:H-B+4,stroke:"var(--mut)"}));
    kids.push(svgEl("text",{x:X(t),y:H-B+16,"text-anchor":i===0?"start":i===n?"end":"middle","font-size":"11",fill:"var(--mut)"},[lab])); }
  kids.push(svgEl("line",{x1:ML,x2:W-R,y1:H-B,y2:H-B,stroke:"var(--mut)"}));
  kids.push(svgEl("line",{x1:ML,x2:ML,y1:T,y2:H-B,stroke:"var(--mut)"}));
  var d=pts.map(function(p,i){ return (i?"L":"M")+X(p.t).toFixed(1)+" "+Y(p.v).toFixed(1); }).join(" ");
  kids.push(svgEl("path",{d:d+" L"+X(t1)+" "+(H-B)+" L"+X(t0)+" "+(H-B)+" Z",fill:"var(--acc)","fill-opacity":"0.12",stroke:"none"}));
  kids.push(svgEl("path",{d:d,fill:"none",stroke:"var(--acc)","stroke-width":"2"}));
  var xl=o.x||L("время"); if(span<=2*86400 && xl===L("дата")) xl=L("время");   // на оси часы, а не даты
  kids.push(svgEl("text",{x:(ML+W-R)/2,y:H-2,"text-anchor":"middle","font-size":"11",fill:"var(--mut)"},[xl]));
  kids.push(svgEl("text",{x:12,y:(T+H-B)/2,"text-anchor":"middle","font-size":"11",fill:"var(--mut)",transform:"rotate(-90 12 "+((T+H-B)/2)+")"},[o.y||""]));
  box.appendChild(svgEl("svg",{viewBox:"0 0 "+W+" "+H,style:"width:100%;height:auto;display:block"},kids));
  return box;
}
function tabClan(m){
  var box=el("div"); m.appendChild(box);
  load(box,"/api/clan",function(d){
    if(d.none){ box.appendChild(card(L("Клан"),[el("div",{class:"muted"},[L("Вы не состоите в клане.")])])); return; }
    box.appendChild(card(d.name,[kv([[L("Участников"),d.size+(d.max?" / "+d.max:"")],[L("Сейчас в игре"),d.online],[L("Рейтинг"),d.rating],
      [L("Очки клана"),d.clan_point],[L("Клан-технологий"),d.tech.length]]),
      d.tech_named.length? el("div",{class:"chips",style:"margin-top:8px"},d.tech_named.map(function(x){ return el("span",{class:"chip"},[x.label]); })) : null]));
    box.appendChild(card(L("Состав"),[el("div",{class:"scroll"},[table([L("Игрок"),L("Роль"),L("Уровень"),L("Специализация"),L("Был")],d.members,function(x){
      return [el("span",{},[x.online? el("span",{class:"pill ok"},["●"]):null," "+x.name]), x.role_name, x.level==null?"":x.level,
        x.spec? "+"+x.spec.positive+" / −"+x.spec.negative : "",
        x.online? L("сейчас") : (x.last_seen_h==null? "" : x.last_seen_h<48? x.last_seen_h+L(" ч назад") : Math.round(x.last_seen_h/24)+L(" дн назад"))]; })])]));
    var h=d.history||{};
    if(h.series&&h.series.length>1){ var s=function(k){ return h.series.map(function(p){ return {t:p.t,v:p[k]}; }); };
      box.appendChild(card(L("Рост клана (30 дней)"),[el("div",{class:"row",style:"align-items:flex-start;gap:16px"},[chart(s("rating"),{title:L("Рейтинг"),y:L("рейтинг"),x:L("дата")}),chart(s("cp"),{title:L("Очки клана"),y:L("очки"),x:L("дата")}),chart(s("size"),{title:L("Состав"),y:L("участников"),x:L("дата"),zero:true})])])); }
    if(h.events&&h.events.length) box.appendChild(card(L("События"),[el("div",{class:"scroll small"},h.events.slice(0,100).map(function(e){
      return el("div",{},[el("span",{class:"muted"},[e.ts+"  "]), (CE[e.kind]||e.kind)+" ", e.name||"",
        e.kind==="role"? " "+e.was+" → "+e.role : e.kind==="tech"? " "+(e.label||e.tech) : ""]); }))]));
  });
}

// ---------------------------------------------------------------- сервер
function tabServer(m, path){
  var box=el("div"); m.appendChild(box);
  load(box,path||"/api/server",function(d){
    box.appendChild(card(L("Сервер"),[kv([[L("Статус"),el("span",{class:"pill "+(d.game_up?"ok":"err")},[d.game_up?L("работает"):L("не запущен")])],
      [L("Сейчас онлайн"),d.online.length],[L("Пик за сутки"),d.online_peak]].concat(d.updated?
      [[L("Обновлено"),new Date(d.updated*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"})+L(" (раз в 10 мин)")]] : [])),
      el("div",{style:"margin-top:10px"},[chart(d.online_series,{title:L("Онлайн за 24 часа"),y:L("игроков"),x:L("время"),zero:true,wide:true})])]));
    function top(title,rows,col){ return card(title,[rows.length? table(["#",L("Игрок"),col],rows,function(r){ return [rows.indexOf(r)+1, r.name, r.v]; })
      : el("div",{class:"muted"},[L("пока нет данных")])]); }
    box.appendChild(el("div",{class:"grid"},[
      card(L("Сезонный рейтинг"),[d.rating.length? table(["#",L("Игрок"),L("Награда")],d.rating,function(r){ return [d.rating.indexOf(r)+1,r.name,r.reward? r.reward+L(" ускор."):""]; }) : el("div",{class:"muted"},[L("пока нет данных")])]),
      top(L("Торговцы"),d.traders,L("Продаж")),
      card(L("Кланы"),[d.clans.length? table([L("Клан"),L("Рейтинг"),L("За 7 дней")],d.clans,function(c){ return [c.name,c.rating,c.growth==null?"":(c.growth>0?"+":"")+c.growth]; })
        : el("div",{class:"muted"},[L("пока нет данных")])])]));
    box.appendChild(card(L("Сейчас на сервере (")+d.online.length+")",[d.online.length?
      el("div",{class:"scroll"},[table(["#",L("Игрок"),L("Уровень"),L("Клан")],d.online,function(p){ return [d.online.indexOf(p)+1,p.name,p.level==null?"":p.level,p.clan||"—"]; })])
      : el("div",{class:"muted"},[L("никого")])]));
  });
}

api("/api/session").then(function(d){ S.nick=d.authed? d.nick:""; S.staff=d.staff||null; S.viewAs=d.view_as||null; if(d.title) document.title=d.title; render(); })
  .catch(function(){ render(); });
</script>
</body>
</html>
"""
