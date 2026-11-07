# -*- coding: utf-8 -*-
"""Управление Steam и игрой Sigma World Online.

Функции жизненного цикла Steam/игры возвращают тройку ``(ok, msg_key, params)``:
``msg_key`` — ключ i18n (``gc.*``), ``params`` — словарь подстановок (может быть
пустым). Перевод делает вызывающий (bot по языку пользователя, watchdog по
языку по умолчанию). ``restart_vm`` и ``disable_bot_task`` возвращают
``(ok, text)`` с сырым системным выводом — переводить там нечего.
"""
import logging
import os
import subprocess
import time

import players
import sysinfo
import worldguard

# Опасные для мира операции — перед ними world_exit(), между ними — action-лок
# (см. common.try_action_lock). Порядок и коды совпадают с cmd/op у bot.py/webui.py.
LOCKED_OPS = ("stopgame", "restartgame", "restartsteam", "restartvm")

WORLD_EXIT_WAIT = 180  # 3 минуты на корректную остановку мира после exit1.txt
# Файлы-флаги сервера (ZGameManager.CheckExit): exit.txt — выход сразу, exit1.txt — игрокам
# отсчёт 60 с (MsgServerStop), exit5.txt — отсчёт 300 с; затем мир сохраняется и пишет close.txt.
EXIT5_WAIT = 480       # 5 минут отсчёта + сохранение
EXIT_FLAGS = ("exit.txt", "exit1.txt", "exit5.txt")


def clear_exit_flags(cfg, reason=""):
    """Удаляет из корня мира не подхваченные флаги остановки. Мир забирает флаг,
    только пока он запущен; если флаг пережил остановку (игра была в меню, её
    убили по таймауту), следующий запуск мира подхватит его и сам остановится
    через 60/300 с — так 30.10 на тестовой VM получился цикл перезапусков."""
    world_dir = players.find_world_dir(cfg)
    if not world_dir:
        return
    for flag in EXIT_FLAGS:
        path = os.path.join(world_dir, flag)
        if os.path.exists(path):
            try:
                os.remove(path)
                logging.info("gamectl: удалён не подхваченный %s%s", flag, " (%s)" % reason if reason else "")
            except OSError as e:
                logging.warning("gamectl: не удалось удалить %s: %s", path, e)


def request_world_exit(cfg, wait=WORLD_EXIT_WAIT, flag="exit1.txt"):
    """Просит мир сохраниться и остановиться корректно перед тем, как рубить
    Steam/игру/VM: кладёт пустой флаг ``flag`` в корень активного мира (сервер
    сам подхватывает его, показывает игрокам отсчёт и завершается штатно) и ждёт
    до ``wait`` секунд — пока процесс игры не закроется или мир не допишет
    ``close.txt`` (маркер конца сохранения; сам SigmaWorld.exe после остановки
    мира не закрывается, а уходит в меню). Если игра не запущена — миру нечего
    останавливать, флаг не нужен."""
    if not game_running(cfg):
        return
    world_dir = players.find_world_dir(cfg)
    if not world_dir:
        logging.warning("gamectl: игра запущена, но каталог мира не найден — %s не создан", flag)
        return
    path = os.path.join(world_dir, flag)
    try:
        open(path, "w", encoding="utf-8").close()
    except OSError as e:
        logging.warning("gamectl: не удалось создать %s: %s", path, e)
        return
    logging.info("gamectl: %s создан — жду до %d с корректной остановки мира", path, wait)
    close_marker = os.path.join(world_dir, "close.txt")
    t0 = time.time()
    while time.time() - t0 < wait:
        time.sleep(5)
        if not game_running(cfg):
            logging.info("gamectl: игра закрылась через %d с после %s", time.time() - t0, flag)
            time.sleep(5)  # дать дописать файлы
            return
        try:
            closed = os.path.getmtime(close_marker) >= t0 - 1
        except OSError:
            closed = False
        if closed:
            logging.info("gamectl: мир сохранён и остановлен через %d с после %s (close.txt)",
                         time.time() - t0, flag)
            time.sleep(5)
            return
    logging.warning("gamectl: мир не отреагировал на %s за %d с", flag, wait)
    clear_exit_flags(cfg, "таймаут")


def _run(cmd, timeout=30):
    logging.info("run: %s", " ".join(str(c) for c in cmd))
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return (
            r.returncode,
            r.stdout.decode("cp866", "replace"),
            r.stderr.decode("cp866", "replace"),
        )
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except Exception as e:  # noqa: BLE001
        return -2, "", str(e)


def steam_running():
    return bool(sysinfo.find_procs(["steam.exe"]))


def game_running(cfg):
    return bool(sysinfo.find_procs(["sigmaworld.exe"], cfg.get("game_install_dir")))


def start_steam(cfg, wait=25):
    if steam_running():
        return True, "gc.steam_already_running", {}
    subprocess.Popen([cfg["steam_exe"], "-silent"], close_fds=True)
    for _ in range(wait):
        time.sleep(1)
        if steam_running():
            return True, "gc.steam_started", {}
    return False, "gc.steam_timeout", {"sec": wait}


def stop_steam(cfg, wait=25):
    if not steam_running():
        return True, "gc.steam_already_stopped", {}
    _run([cfg["steam_exe"], "-shutdown"], timeout=10)
    for _ in range(wait):
        time.sleep(1)
        if not steam_running():
            return True, "gc.steam_stopped", {}
    _run(["taskkill", "/F", "/T", "/IM", "steam.exe"])
    time.sleep(2)
    return (not steam_running()), "gc.steam_killed", {}


def start_game(cfg, ensure_steam=True, wait=60):
    if game_running(cfg):
        return True, "gc.game_already_running", {}
    if ensure_steam and not steam_running():
        ok, key, params = start_steam(cfg)
        if not ok:
            return False, key, params
        time.sleep(8)
    clear_exit_flags(cfg, "перед запуском игры")
    worldguard.check_before_start(cfg, "перед запуском игры")
    url = "steam://rungameid/%d" % cfg["game_appid"]
    try:
        os.startfile(url)  # noqa: S606  (запуск в интерактивной сессии — намеренно)
    except OSError:
        subprocess.Popen(["explorer.exe", url])
    for _ in range(wait):
        time.sleep(1)
        if game_running(cfg):
            return True, "gc.game_started", {}
    return False, "gc.game_timeout", {"sec": wait}


def stop_game(cfg):
    if not game_running(cfg):
        return True, "gc.game_already_stopped", {}
    request_world_exit(cfg)
    _run(["taskkill", "/F", "/IM", "SigmaWorld.exe"])
    _run(["taskkill", "/F", "/IM", "UnityCrashHandler64.exe"])
    time.sleep(2)
    return (not game_running(cfg)), "gc.game_stopped", {}


def restart_game(cfg):
    stop_game(cfg)
    time.sleep(3)
    return start_game(cfg)


def restart_steam(cfg):
    request_world_exit(cfg)
    stop_steam(cfg)
    time.sleep(3)
    ok, key, params = start_steam(cfg)
    if ok:
        return True, "gc.steam_restarted", {}
    return False, key, params


def restart_vm(cfg, reason="SigmaSteamBot restart", flag="exit1.txt", wait=WORLD_EXIT_WAIT):
    request_world_exit(cfg, wait, flag)
    rc, out, err = _run(["shutdown", "/r", "/t", "3", "/f", "/c", reason], timeout=10)
    return rc == 0, (err or out or ("rc=%d" % rc))


def disable_bot_task(task_name="SigmaSteamBot"):
    """Отключить задачу планировщика супервизора, чтобы он не поднялся заново.

    Задача SigmaSteamBot стартует и по входу в систему, и авто-рестартом раз в 2
    минуты; без её отключения простой выход процесса ничего не даст.
    """
    rc, out, err = _run(["schtasks", "/Change", "/TN", task_name, "/DISABLE"], timeout=20)
    return rc == 0, (err.strip() or out.strip() or ("rc=%d" % rc))
