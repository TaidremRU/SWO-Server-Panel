# -*- coding: utf-8 -*-
"""Хост говорит в игровой чат: объявления (MOTD) по расписанию, «сказать» из веб-панели
и Telegram, приветствие игрока при входе, ответы на !команды в чате.

Серверного «say» в игре нет — строки печатает клиент хоста (``nav.py say`` через задачу
SigmaNav, см. runner), сообщение уходит от имени персонажа хоста. Поэтому всё идёт одной
очередью: между строками не меньше ``chat_ui.min_interval_seconds`` (антиспам игры:
3 сообщения за 1.5 с — «Autoban» и мут на 10 мин), за один запуск nav — до MAX_BATCH строк.

Входы игроков — новые строки ``analytics.txt`` (register/enter), команды — новые строки
``Logs/chat_0..2.txt``; читается только дописанное с прошлого прохода (смещения в
hostchat_state.json), старые сообщения на старте не обрабатываются.
"""
import collections
import datetime
import json
import logging
import os
import threading
import time
import uuid

import i18n
import players
import runner
import sysinfo

CHANNELS = {0: "World", 1: "English", 2: "Russian"}  # chat_N.txt -> канал в окне чата
CHANNEL_LANG = {1: "en", 2: "ru"}                    # World — язык из hostchat.lang
MAX_BATCH = 5
MAX_LEN = 180          # длиннее — режем по словам на несколько строк
MAX_QUEUE = 30
ITEM_TTL = 600         # не отправленное за 10 мин (игра лежит, чат закрыт) — выбрасываем
RETRY_SECONDS = 60
WELCOME_NICK_WAIT = 900  # новичка игра дописывает в user_list.json не сразу (до ~7 мин) — ждём ник

DEFAULTS = {
    "enabled": True,
    "channel": "World",
    "lang": "ru",
    "host_nick": "Host",
    "min_online": 1,          # объявления — только если на сервере есть кто-то кроме хоста
    "announcements": [],      # [{id, text, every_minutes, at: "HH:MM, HH:MM", channel, enabled}]
    "welcome": {"enabled": False, "text": "", "text_new": "", "delay_seconds": 30, "cooldown_hours": 12},
    "commands": {"enabled": True, "prefix": "!", "cooldown_seconds": 20, "custom": {}},
}

_ALIASES = {"help": "help", "помощь": "help", "команды": "help",
            "online": "online", "онлайн": "online",
            "time": "time", "время": "time", "uptime": "time",
            "top": "top", "топ": "top",
            "restart": "restart", "рестарт": "restart", "перезагрузка": "restart"}


def settings(cfg):
    """Конфиг hostchat с умолчаниями (вложенные словари — тоже)."""
    raw = cfg.get("hostchat") or {}
    out = {}
    for k, v in DEFAULTS.items():
        if isinstance(v, dict):
            out[k] = dict(v, **(raw.get(k) or {}))
        else:
            out[k] = raw.get(k, v)
    return out


def split_text(text, limit=MAX_LEN):
    """Строки по переводам строк, длинные — по словам до ``limit`` символов. «<» и «>» игра
    всё равно вырезает — убираем сразу, чтобы в журнале было то, что увидят игроки."""
    out = []
    for para in str(text).replace("<", "").replace(">", "").splitlines():
        para = " ".join(para.split())
        while len(para) > limit:
            cut = para.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            out.append(para[:cut].strip())
            para = para[cut:].strip()
        if para:
            out.append(para)
    return out


class HostChat(threading.Thread):
    def __init__(self, cfg, state):
        super().__init__(name="hostchat", daemon=True)
        self.cfg = cfg
        self.state = state
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._queue = collections.deque()   # {text, channel, src, ts}
        self.recent = collections.deque(maxlen=60)
        self._retry_at = 0.0
        self._pending_welcome = {}          # uid -> (due_epoch, new, enter_epoch)
        self._cmd_last = {}                 # nick -> epoch
        self._path = os.path.join(cfg.get("base_dir", "."), "hostchat_state.json")
        self._st = self._load()

    # ---------- состояние (смещения в файлах, когда что отправлено) ----------
    def _load(self):
        try:
            with open(self._path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d.setdefault("ann_last", {})
        d.setdefault("welcomed", {})
        d.setdefault("pos", {})
        return d

    def _save(self):
        try:
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._st, f, ensure_ascii=False)
            os.replace(tmp, self._path)
        except OSError:
            logging.exception("hostchat: не сохранить %s", self._path)

    def stop(self):
        self._stop.set()

    # ---------- очередь ----------
    def say(self, text, channel=None, src="panel"):
        """Поставить текст в очередь. -> (ok, число строк | причина)."""
        s = settings(self.cfg)
        if not s["enabled"]:
            return False, "disabled"
        lines = split_text(text)
        if not lines:
            return False, "empty"
        ch = channel if channel in CHANNELS.values() else s["channel"]
        with self._lock:
            if len(self._queue) + len(lines) > MAX_QUEUE:
                return False, "queue_full"
            for ln in lines:
                self._queue.append({"text": ln, "channel": ch, "src": src, "ts": time.time()})
        self._retry_at = 0.0
        return True, len(lines)

    def status(self):
        with self._lock:
            q = list(self._queue)
        return {"queue": q, "recent": list(self.recent)[::-1]}

    def _flush(self):
        now = time.time()
        with self._lock:
            while self._queue and now - self._queue[0]["ts"] > ITEM_TTL:
                it = self._queue.popleft()
                self.recent.append(dict(it, sent=now, ok=False, err="expired"))
            if not self._queue or now < self._retry_at:
                return
            ch = self._queue[0]["channel"]
            batch = []
            for it in list(self._queue):
                if it["channel"] != ch or len(batch) >= MAX_BATCH:
                    break
                batch.append(it)
        with open(os.path.join(self.cfg.get("base_dir", "."), "nav_say.json"), "w", encoding="utf-8") as f:
            json.dump({"lines": [it["text"] for it in batch], "channel": ch}, f, ensure_ascii=False)
        ok, out = runner.run_nav("say", timeout=60 + 10 * len(batch))
        ok = "say: итог = OK" in out
        with self._lock:
            if ok:
                for it in batch:
                    if self._queue and self._queue[0] is it:
                        self._queue.popleft()
                    self.recent.append(dict(it, sent=time.time(), ok=True))
            else:
                self._retry_at = time.time() + RETRY_SECONDS
        if not ok:
            reason = next((ln.split("итог = ", 1)[1] for ln in out.splitlines() if "say: итог = " in ln), "?")
            logging.warning("hostchat: не отправлено (%s), повтор через %d с", reason, RETRY_SECONDS)
        else:
            logging.info("hostchat: в %s отправлено %d стр.", ch, len(batch))

    # ---------- новые строки в логах игры ----------
    def _new_lines(self, path, key):
        """Дописанные с прошлого раза строки файла. Первый проход — с конца файла."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return []
        pos = self._st["pos"].get(key)
        if pos is None or size < pos:       # впервые или файл пересоздан — старое не трогаем
            self._st["pos"][key] = size
            return []
        if size == pos:
            return []
        with open(path, "rb") as f:
            f.seek(pos)
            data = f.read(size - pos)
        cut = data.rfind(b"\n") + 1          # неполную последнюю строку — в следующий раз
        self._st["pos"][key] = pos + cut
        return data[:cut].decode("utf-8", "replace").splitlines()

    def _scan(self, world_dir):
        s = settings(self.cfg)
        tag = os.path.basename(world_dir.rstrip("\\/"))
        pos_before = dict(self._st["pos"])
        # входы/регистрации
        new_regs = set()
        for ln in self._new_lines(os.path.join(world_dir, "analytics.txt"), tag + ":analytics"):
            m = players._LINE_RX.match(ln)
            if not m:
                continue
            kind, uid = m.group(2), int(m.group(3))
            if kind == "register":
                new_regs.add(uid)
            elif kind == "enter" and s["welcome"]["enabled"]:
                now = time.time()
                due = now + float(s["welcome"].get("delay_seconds") or 0)
                self._pending_welcome[uid] = (due, uid in new_regs or self._pending_welcome.get(uid, (0, False, 0))[1], now)
        for uid in new_regs:
            if uid in self._pending_welcome:
                self._pending_welcome[uid] = self._pending_welcome[uid][:1] + (True,) + self._pending_welcome[uid][2:]
        # команды в чате
        if s["commands"]["enabled"]:
            for n, ch in CHANNELS.items():
                for ln in self._new_lines(os.path.join(world_dir, "Logs", "chat_%d.txt" % n), "%s:chat%d" % (tag, n)):
                    m = players._CHAT_TS_RX.match(ln)
                    if not m or ": " not in m.group(2):
                        continue
                    nick, text = m.group(2).split(": ", 1)
                    self._command(world_dir, s, n, nick.strip(), text.strip())
        if self._st["pos"] != pos_before:
            self._save()

    def _welcome_due(self, world_dir):
        s = settings(self.cfg)
        now = time.time()
        due = [u for u, (t, _n, _e) in self._pending_welcome.items() if t <= now]
        if not due:
            return
        per, _ = players.parse_analytics(os.path.join(world_dir, "analytics.txt"))
        names = players.load_user_list(world_dir)
        cool = float(s["welcome"].get("cooldown_hours") or 0) * 3600
        for uid in due:
            _t, new, entered = self._pending_welcome.pop(uid)
            nick = names.get(uid) or ""
            u = per.get(uid) or {}
            if not nick and u.get("online") and now - entered < WELCOME_NICK_WAIT:
                self._pending_welcome[uid] = (now + 30, new, entered)
                continue
            if not nick or nick == s["host_nick"] or not u.get("online"):
                continue
            last = float(self._st["welcomed"].get(str(uid)) or 0)
            if cool and now - last < cool:
                continue
            new = new or int(u.get("sessions") or 0) <= 1
            tpl = (s["welcome"].get("text_new") if new else "") or s["welcome"].get("text") or ""
            if not tpl.strip():
                continue
            if self.say(tpl.replace("{nick}", nick), src="welcome")[0]:
                self._st["welcomed"][str(uid)] = now
                self._save()

    def _command(self, world_dir, s, n, nick, text):
        c = s["commands"]
        prefix = c.get("prefix") or "!"
        if nick == s["host_nick"] or not text.startswith(prefix):
            return
        word = text[len(prefix):].split(" ", 1)[0].lower()
        custom = {str(k).lower().lstrip(prefix): v for k, v in (c.get("custom") or {}).items()}
        cmd = _ALIASES.get(word) or (word if word in custom else None)
        if not cmd:
            return
        now = time.time()
        if now - self._cmd_last.get(nick, 0) < float(c.get("cooldown_seconds") or 0):
            return
        self._cmd_last[nick] = now
        lang = CHANNEL_LANG.get(n) or s["lang"]
        reply = custom.get(cmd) if cmd in custom else self._builtin(world_dir, s, cmd, lang)
        if reply:
            self.say(reply, channel=CHANNELS[n], src="cmd:%s %s" % (nick, cmd))

    def _builtin(self, world_dir, s, cmd, lang):
        t = lambda k, **kw: i18n.t(lang, "hostchat." + k, **kw)  # noqa: E731
        prefix = s["commands"].get("prefix") or "!"
        if cmd == "help":
            names = ["help", "online", "time", "top", "restart"] + sorted(s["commands"].get("custom") or {})
            return t("help", cmds=", ".join(prefix + x for x in names))
        if cmd == "online":
            per, _ = players.parse_analytics(os.path.join(world_dir, "analytics.txt"))
            names = players.load_user_list(world_dir)
            n = sum(1 for uid, u in per.items() if u.get("online") and names.get(uid) != s["host_nick"])
            return t("online", n=n)
        if cmd == "time":
            procs = sysinfo.find_procs(["sigmaworld.exe"], self.cfg.get("game_install_dir"))
            up = int(time.time() - min(p.info["create_time"] for p in procs)) if procs else 0
            return t("time", now=datetime.datetime.now().strftime("%H:%M"),
                     up=t("hm", h=up // 3600, m=up % 3600 // 60))
        if cmd == "top":
            r = players.rating_top(self.cfg, 5)
            if not r.get("ok") or not r.get("top"):
                return t("top_none")
            return t("top", list=", ".join("%d. %s" % (i, p["name"]) for i, p in enumerate(r["top"], 1)))
        if cmd == "restart":
            pr = (self.cfg.get("watchdog") or {}).get("planned_restart") or {}
            if not pr.get("enabled", True):
                return t("restart_off")
            return t("restart", window=pr.get("window", "05:00-08:00"))
        return None

    # ---------- объявления по расписанию ----------
    def _announce(self, world_dir):
        s = settings(self.cfg)
        items = [a for a in s["announcements"] if a.get("enabled", True) and (a.get("text") or "").strip()]
        if not items:
            return
        per, _ = players.parse_analytics(os.path.join(world_dir, "analytics.txt"))
        names = players.load_user_list(world_dir)
        online = sum(1 for uid, u in per.items() if u.get("online") and names.get(uid) != s["host_nick"])
        if online < int(s.get("min_online") or 0):
            return
        now = datetime.datetime.now()
        ts = time.time()
        last = self._st["ann_last"]
        changed = False
        for a in items:
            aid = str(a.get("id") or a["text"][:40])
            every = float(a.get("every_minutes") or 0) * 60
            if every:
                key = aid + ":every"
                if key not in last:                       # отсчёт — с момента появления объявления
                    last[key] = ts
                    changed = True
                elif ts - last[key] >= every:
                    last[key] = ts
                    changed = True
                    self.say(a["text"], channel=a.get("channel") or None, src="motd")
            for hm in str(a.get("at") or "").replace(";", ",").split(","):
                hm = hm.strip()
                try:
                    hh, mm = (int(x) for x in hm.split(":"))
                except ValueError:
                    continue
                at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                key = "%s:at%02d%02d" % (aid, hh, mm)
                if at <= now < at + datetime.timedelta(minutes=10) and last.get(key) != now.strftime("%Y-%m-%d"):
                    last[key] = now.strftime("%Y-%m-%d")
                    changed = True
                    self.say(a["text"], channel=a.get("channel") or None, src="motd")
        if changed:
            self._save()

    # ---------- цикл ----------
    def run(self):
        if self._stop.wait(60):          # дать подняться игре/автовходу
            return
        tick = 0
        while not self._stop.is_set():
            try:
                if settings(self.cfg)["enabled"] and players.game_running():
                    world_dir = players.find_world_dir(self.cfg)
                    if world_dir:
                        self._scan(world_dir)
                        self._welcome_due(world_dir)
                        if tick % 6 == 0:
                            self._announce(world_dir)
                    self._flush()
            except Exception:  # noqa: BLE001
                logging.exception("hostchat: ошибка прохода")
            tick += 1
            self._stop.wait(5)


def new_id():
    return uuid.uuid4().hex[:8]
