# -*- coding: utf-8 -*-
"""Watchdog: поддерживает Steam и игру запущенными, шлёт события в Telegram."""
import datetime
import logging
import threading
import time
from collections import deque

import common
import gamectl
import i18n
import players
import sysinfo
import worldguard

try:
    import psutil
except Exception:  # noqa: BLE001
    psutil = None

MB = 1024 * 1024


class Watchdog(threading.Thread):
    def __init__(self, cfg, state, alert):
        super().__init__(name="watchdog", daemon=True)
        self.cfg = cfg
        self.state = state
        self.alert = alert  # callable(text)
        # алерты watchdog идут всем админам сразу — язык по умолчанию из конфига
        self._alang = i18n.norm(cfg.get("telegram", {}).get("default_lang", i18n.DEFAULT))

        wd = cfg.get("watchdog", {})
        self.enabled = state.data.get("watchdog_enabled")
        if self.enabled is None:
            self.enabled = wd.get("enabled", True)
        self.apply()
        self._login_state = "idle"  # idle | running | done; do_seq сам определит «уже в игре»
        self._game_up_since = 0.0
        self._login_next = 0.0
        self._last_game_pid = None

        self._restarts = deque()
        self._last_launch = 0.0
        self._prev_game = None
        self._prev_steam = None
        self._limit_warned = False
        self._stop = threading.Event()

        # зафиксировать актуальное значение сразу, чтобы /status не показал «выкл» до первого тика
        with self.state.lock:
            self.state.data["watchdog_enabled"] = self.enabled
        self.state.save()

    def apply(self):
        """Пересчитать параметры из ``self.cfg`` (общий объект с webui/config.json).

        Вызывается из ``__init__`` и веб-панелью после сохранения настроек —
        auto_start_*/grace/лимиты/интервалы применяются на лету, без
        перезапуска задачи планировщика.
        """
        wd = self.cfg.get("watchdog", {})
        self.auto_steam = wd.get("auto_start_steam", True)
        self.auto_game = wd.get("auto_start_game", True)
        self.auto_login = wd.get("auto_login", True)
        self.grace = wd.get("grace_after_launch_seconds", 150)
        self.max_per_hour = wd.get("max_restarts_per_hour", 8)
        self.poll = self.cfg.get("poll_seconds", 30)
        self.login_settle = wd.get("login_settle_seconds", 25)
        self.login_retry = wd.get("login_retry_seconds", 120)
        pr = wd.get("planned_restart") or {}
        self.pr_enabled = pr.get("enabled", True)
        self.pr_rss_mb = pr.get("steam_rss_mb", 4000)
        self.pr_hard_mb = pr.get("steam_rss_hard_mb", 6000)
        self.pr_max_days = pr.get("max_uptime_days", 5)
        self.pr_window = pr.get("window", "05:00-08:00")
        self.pr_max_online = pr.get("max_online", 1)
        self.restart_misses = int(wd.get("restart_after_misses", 5) or 0)

    def stop(self):
        self._stop.set()

    def set_enabled(self, val):
        self.enabled = bool(val)
        with self.state.lock:
            self.state.data["watchdog_enabled"] = self.enabled
        self.state.save()
        logging.info("watchdog enabled -> %s", self.enabled)

    def _rate_ok(self):
        now = time.time()
        while self._restarts and now - self._restarts[0] > 3600:
            self._restarts.popleft()
        return len(self._restarts) < self.max_per_hour

    def _mark_restart(self, kind):
        self._restarts.append(time.time())
        with self.state.lock:
            key = "game_restarts" if kind == "game" else "steam_restarts"
            self.state.data[key] = self.state.data.get(key, 0) + 1
            self.state.data["last_restart_ts"] = time.time()
        self.state.save()

    def run(self):
        delay = self.cfg.get("initial_delay_seconds", 45)
        logging.info("watchdog: первый прогон через %d с", delay)
        if self._stop.wait(delay):
            return
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                logging.exception("watchdog tick error")
            self._stop.wait(self.poll)

    def _t(self, key, **kw):
        return i18n.t(self._alang, key, **kw)

    def _gc(self, res):
        """(ok, key, params) от gamectl -> (ok, локализованная строка)."""
        ok, key, params = res
        return ok, i18n.t(self._alang, key, **(params or {}))

    def _limit_msg(self):
        if not self._limit_warned:
            self._limit_warned = True
            self.alert(self._t("wd_alert.limit", n=self.max_per_hour))

    def _game_pid(self):
        pids = [p.pid for p in sysinfo.find_procs(["sigmaworld.exe"], self.cfg.get("game_install_dir"))]
        return min(pids) if pids else None

    def _tick(self):
        cfg = self.cfg
        steam_up = gamectl.steam_running()
        game_up = gamectl.game_running(cfg)

        # новый инстанс игры (PID сменился) -> нужен новый вход, даже если «падение» проскочили между тиками
        pid = self._game_pid()
        if pid != getattr(self, "_last_game_pid", None):
            if pid is not None and getattr(self, "_last_game_pid", None) is not None:
                logging.info("watchdog: новый PID игры %s (был %s) — сбрасываю login_state", pid, self._last_game_pid)
            self._last_game_pid = pid
            self._login_state = "idle"
            self._game_up_since = time.time() if pid else 0.0
            if pid is not None:
                self._unlisted_baseline()

        if self._prev_steam is True and not steam_up:
            self.alert(self._t("wd_alert.steam_exited"))
        if self._prev_game is True and not game_up:
            self.alert(self._t("wd_alert.game_closed", name=cfg["game_name"]))

        if self.enabled:
            within_grace = (time.time() - self._last_launch) < self.grace
            if self.auto_steam and not steam_up:
                if self._rate_ok():
                    self.alert(self._t("wd_alert.steam_down_starting"))
                    ok, msg = self._gc(gamectl.start_steam(cfg))
                    self._last_launch = time.time()
                    self._mark_restart("steam")
                    self.alert(self._t("wd_alert.result_ok" if ok else "wd_alert.result_fail", msg=msg))
                    steam_up = ok
                else:
                    self._limit_msg()
            elif steam_up and self.auto_game and not game_up and not within_grace:
                if self._rate_ok():
                    self.alert(self._t("wd_alert.game_down_starting"))
                    ok, msg = self._gc(gamectl.start_game(cfg))
                    self._last_launch = time.time()
                    self._mark_restart("game")
                    self.alert(self._t("wd_alert.result_ok" if ok else "wd_alert.result_fail", msg=msg))
                    game_up = ok
                else:
                    self._limit_msg()
            if steam_up and game_up and self.restart_misses and self._login_state != "running":
                self._unlisted_check()
            if self._rate_ok():
                self._limit_warned = False

        # авто-вход в игру: игра поднялась, но мы не в игре -> прогнать последовательность
        if not game_up:
            self._login_state = "idle"
            self._game_up_since = 0.0
        else:
            if self._game_up_since == 0.0:
                self._game_up_since = time.time()
            if (self.auto_login and self._login_state == "idle"
                    and time.time() - self._game_up_since >= self.login_settle
                    and time.time() >= self._login_next):
                self._start_login()

        if self.enabled and self.pr_enabled and steam_up:
            try:
                self._planned_restart_check()
            except Exception:  # noqa: BLE001
                logging.exception("watchdog: planned restart check error")

        try:
            snap = sysinfo.collect(cfg, self.state)
            with self.state.lock:
                self.state.data["last_snapshot"] = snap
                self.state.data["watchdog_enabled"] = self.enabled
                self.state.data["login_state"] = self._login_state
            self.state.save()
        except Exception:  # noqa: BLE001
            logging.exception("collect error")

        self._prev_steam = steam_up
        self._prev_game = game_up

    def _start_login(self):
        self._login_state = "running"

        def work():
            try:
                import runner

                gamectl.clear_exit_flags(self.cfg, "перед автовходом")
                worldguard.check_before_start(self.cfg, "перед автовходом")
                ok, _out = runner.run_nav("seq login", timeout=280)
            except Exception:  # noqa: BLE001
                logging.exception("auto-login error")
                ok = False
            if ok:
                self._login_state = "done"
                self.alert(self._t("wd_alert.login_ok"))
            else:
                self._login_state = "idle"
                self._login_next = time.time() + self.login_retry
                self.alert(self._t("wd_alert.login_retry", sec=self.login_retry))

        threading.Thread(target=work, name="autologin", daemon=True).start()

    # ---------- перезапуск игры, если сервера нет в списке Steam ----------
    # Игра запущена, но сервер пропал из публичного списка (мир не поднялся, завис, отвалился
    # от Steam) — бот-монитор считает промахи подряд в state["monitor_astral"]. После
    # ``restart_after_misses`` промахов игра перезапускается штатно (exit1.txt: отсчёт 60 с,
    # сохранение), дальше автовход. Следующий перезапуск — только ещё через столько же промахов.

    def _unlisted_baseline(self):
        """Новый процесс игры: промахи, набранные до него, не в счёт. Иначе после долгого простоя
        (07.11: мир лежал, счётчик дорос до 10) перезапуск бьёт по только что запущенной игре,
        пока мир ещё грузится."""
        misses = int((self.state.data.get("monitor_astral") or {}).get("misses") or 0)
        if misses <= int(self.state.data.get("unlisted_restart_misses") or 0):
            return
        with self.state.lock:
            self.state.data["unlisted_restart_misses"] = misses
        self.state.save()
        logging.info("watchdog: новый процесс игры — промахи списка серверов считаю заново (было %d)", misses)

    def _unlisted_check(self):
        if not self.cfg.get("monitor", {}).get("enabled", True):
            return
        misses = int((self.state.data.get("monitor_astral") or {}).get("misses") or 0)
        done_at = int(self.state.data.get("unlisted_restart_misses") or 0)
        if done_at and (misses == 0 or misses < done_at):  # сервер вернулся в список — счётчик сброшен
            done_at = 0
            with self.state.lock:
                self.state.data["unlisted_restart_misses"] = 0
            self.state.save()
        if misses - done_at < self.restart_misses:
            return
        if not self._rate_ok():
            self._limit_msg()
            return
        ok, _info = common.try_action_lock(self.state, "watchdog", "restartgame")
        if not ok:
            return
        name = self.cfg.get("monitor", {}).get("server_name") or self.cfg.get("game_name", "")
        logging.warning("watchdog: %s нет в списке серверов %d проверок подряд — штатный перезапуск игры",
                        name, misses)
        with self.state.lock:
            self.state.data["unlisted_restart_misses"] = misses
        self.state.save()
        self.alert(self._t("wd_alert.unlisted_restart", name=name, n=misses))
        ok, msg = self._gc(gamectl.restart_game(self.cfg))
        self._last_launch = time.time()
        self._mark_restart("game")
        self.alert(self._t("wd_alert.result_ok" if ok else "wd_alert.result_fail", msg=msg))

    # ---------- плановая перезагрузка VM ----------
    # steam.exe течёт (~1 ГБ RSS/сутки) и через ~неделю падает с OUT OF MEMORY, а игра
    # без Steam уходит в простой. Поэтому VM перезагружается заранее: мир штатно
    # останавливается через exit5.txt — игроки видят 5-минутный отсчёт (gamectl.restart_vm), после загрузки супервизор
    # поднимает Steam, игру и автовход сам.

    def _in_window(self, now):
        """-> (в окне?, минут до конца окна). Окно ``HH:MM-HH:MM``, может переходить через полночь."""
        try:
            a, b = [x.strip() for x in str(self.pr_window).split("-", 1)]
            ah, am = (int(v) for v in a.split(":"))
            bh, bm = (int(v) for v in b.split(":"))
        except ValueError:
            return False, 0
        cur, start, end = now.hour * 60 + now.minute, ah * 60 + am, bh * 60 + bm
        if start <= end:
            inside = start <= cur < end
        else:
            inside = cur >= start or cur < end
        return inside, (end - cur) % 1440

    def _planned_restart_check(self):
        if psutil is None:
            return
        rss = sum(p.memory_info().rss for p in sysinfo.find_procs(["steam.exe"])) // MB
        up_days = (time.time() - psutil.boot_time()) / 86400
        hard = self.pr_hard_mb and rss >= self.pr_hard_mb
        soft = (self.pr_rss_mb and rss >= self.pr_rss_mb) or (self.pr_max_days and up_days >= self.pr_max_days)
        if not (hard or soft):
            return
        if hard:
            reason = self._t("wd_alert.planned_reason_hard", rss=rss, lim=self.pr_hard_mb)
        else:
            inside, left = self._in_window(datetime.datetime.now())
            if not inside:
                return
            online = players.online_series_recent(self.cfg, hours=1).get("now", 0)
            # ждём малого онлайна, но в последние 15 минут окна — перезагружаем как есть
            if online > self.pr_max_online and left > 15:
                return
            reason = self._t("wd_alert.planned_reason_soft", rss=rss, days="%.1f" % up_days, online=online)
        ok, info = common.try_action_lock(self.state, "watchdog", "restartvm")
        if not ok:
            return
        logging.warning("watchdog: плановая перезагрузка VM — steam %d МБ, аптайм %.1f сут", rss, up_days)
        with self.state.lock:
            self.state.data["planned_restart_ts"] = time.time()
            self.state.data["planned_restart_reason"] = reason
        self.state.save()
        self.alert(self._t("wd_alert.planned_restart", reason=reason))
        ok, text = gamectl.restart_vm(self.cfg, reason="SigmaSteamBot planned restart",
                                      flag="exit5.txt", wait=gamectl.EXIT5_WAIT)
        if not ok:
            self.alert(self._t("wd_alert.result_fail", msg=text))
