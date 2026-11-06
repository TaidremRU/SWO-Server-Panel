"""Проверка файлов мира на «нули» перед стартом мира.

Игра пишет файлы мира без атомарности. Если VM жёстко сбросить посреди записи,
файл остаётся нужного размера, но целиком из байтов 0x00. При следующей загрузке
игра такой файл не читает и чинит по-своему: так 06.11.2026 из-за
``users\\user201.json`` + ``units\\unit5964.json`` она удалила игрока целиком,
а 09.10 битая ``maps\\map6.dt`` уронила загрузку мира.

Поэтому перед запуском игры и перед автовходом (тогда мир и загружается) панель
сканирует ``<мир>\\Data``. Файл, у которого все первые 4 КБ — нули, восстанавливается
из самого свежего ``backup\\arhN.zip``, где он цел. Битый оригинал откладывается
в ``logs\\game_edits\\<ts>_worldguard\\``, о починке уходит тревога.

Настройки: ``players.world_guard {enabled: true, auto_restore: true}``.
"""
import io
import json
import logging
import os
import time
import zipfile
from datetime import datetime

import i18n
import players

HEAD = 4096        # столько первых байт должно быть нулями, чтобы считать файл битым
MIN_SIZE = 64      # мельче не трогаем: terminals.dt2 из 4 нулевых байт (N=0) — норма
MAX_ARCHIVES = 12  # сколько свежих архивов перебирать в поисках целой копии
ACTIVE_WINDOW = 120  # мир считается запущенным, если его журналы менялись за эти секунды

# Кому слать тревогу: supervisor подставляет bot.push_alert.
notify = None


def _guard_cfg(cfg):
    g = ((cfg.get("players") or {}).get("world_guard") or {})
    return bool(g.get("enabled", True)), bool(g.get("auto_restore", True))


def _is_nul(path, size):
    if size < MIN_SIZE:
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(min(HEAD, size))
    except OSError:
        return False
    return bool(head) and not head.strip(b"\0")


def scan(world_dir, since=None):
    """-> [путь относительно Data, с '/'] файлов, начинающихся с HEAD нулевых байт.
    ``since`` — открывать только файлы с mtime новее (открытие ~11 тыс. файлов под
    Defender — около минуты; stat из scandir бесплатный)."""
    data = os.path.join(world_dir, "Data")
    bad = []
    stack = [data]
    while stack:
        d = stack.pop()
        try:
            it = list(os.scandir(d))
        except OSError:
            continue
        for e in it:
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    st = e.stat()
                    if (since is None or st.st_mtime >= since) and _is_nul(e.path, st.st_size):
                        bad.append(os.path.relpath(e.path, data).replace("\\", "/"))
            except OSError:
                continue
    return sorted(bad)


def world_active(cfg, world_dir):
    """Мир загружен и работает: процесс игры жив и её журналы свежие. После остановки
    мира процесс уходит в меню — тогда журналы мира не пишутся."""
    try:
        import gamectl
        if not gamectl.game_running(cfg):
            return False
    except Exception:  # noqa: BLE001
        pass
    now = time.time()
    for name in ("game_state.txt", "log_NetMaster.txt"):
        try:
            if now - os.path.getmtime(os.path.join(world_dir, "Logs", name)) < ACTIVE_WINDOW:
                return True
        except OSError:
            continue
    return False


def _archives(world_dir):
    bd = os.path.join(world_dir, "backup")
    try:
        names = [n for n in os.listdir(bd) if n.lower().endswith(".zip")]
    except OSError:
        return []
    paths = [os.path.join(bd, n) for n in names]
    paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)  # номера arhN плывут — по mtime
    return paths[:MAX_ARCHIVES]


def _good_copy(rel, blob):
    if len(blob) >= MIN_SIZE and not blob[:HEAD].strip(b"\0"):
        return False
    if rel.lower().endswith(".json") and not rel.lower().startswith("world/"):  # world/star*.json — бинарные
        try:
            json.loads(blob.decode("utf-8-sig"))
        except ValueError:
            return False
    return True


def _find_copy(rel, archives, zcache):
    for ap in archives:
        z = zcache.get(ap)
        if z is None:
            try:
                z = zipfile.ZipFile(ap)
                z.index = {i.filename.replace("\\", "/"): i for i in z.infolist()}
            except (OSError, zipfile.BadZipFile):
                z = False
            zcache[ap] = z
        if not z:
            continue
        info = z.index.get(rel)
        if info is None:
            continue
        try:
            blob = z.read(info)
        except (OSError, zipfile.BadZipFile, RuntimeError):
            continue
        if _good_copy(rel, blob):
            return ap, info, blob
    return None


def repair(cfg, world_dir, bad):
    """Восстановить файлы ``bad`` из архивов. -> (fixed [(rel, arh, время копии)], failed [rel])."""
    data = os.path.join(world_dir, "Data")
    base = cfg.get("base_dir", os.path.dirname(os.path.abspath(__file__)))
    bk = os.path.join(base, "logs", "game_edits", datetime.now().strftime("%Y%m%d_%H%M%S") + "_worldguard")
    archives = _archives(world_dir)
    zcache = {}
    fixed, failed = [], []
    try:
        for rel in bad:
            dst = os.path.join(data, *rel.split("/"))
            found = _find_copy(rel, archives, zcache)
            if not found:
                failed.append(rel)
                logging.error("worldguard: %s — целой копии нет в %d свежих архивах", rel, len(archives))
                continue
            ap, info, blob = found
            try:
                save = os.path.join(bk, *rel.split("/"))
                os.makedirs(os.path.dirname(save), exist_ok=True)
                with open(dst, "rb") as src, open(save, "wb") as out:
                    out.write(src.read())
                tmp = dst + ".swtmp"
                with open(tmp, "wb") as f:
                    f.write(blob)
                os.replace(tmp, dst)
                mt = time.mktime(info.date_time + (0, 0, -1))
                os.utime(dst, (mt, mt))
            except OSError as e:
                failed.append(rel)
                logging.error("worldguard: %s — не удалось восстановить: %s", rel, e)
                continue
            when = "%02d.%02d %02d:%02d" % (info.date_time[2], info.date_time[1], info.date_time[3], info.date_time[4])
            fixed.append((rel, os.path.basename(ap), when))
            logging.warning("worldguard: %s восстановлен из %s (копия от %s), битый — в %s", rel, os.path.basename(ap), when, bk)
    finally:
        for z in zcache.values():
            if z:
                z.close()
    return fixed, failed


def _alert(cfg, fixed, failed, bad):
    lang = i18n.norm((cfg.get("telegram") or {}).get("default_lang", i18n.DEFAULT))
    lines = []
    if fixed:
        lines.append(i18n.t(lang, "wg.fixed", n=len(fixed)))
        lines += ["• <code>%s</code> ← %s (%s)" % (r, a, w) for r, a, w in fixed[:15]]
    if failed:
        lines.append(i18n.t(lang, "wg.failed", n=len(failed)))
        lines += ["• <code>%s</code>" % r for r in failed[:15]]
    if not fixed and not failed:
        lines.append(i18n.t(lang, "wg.found", n=len(bad)))
        lines += ["• <code>%s</code>" % r for r in bad[:15]]
    if notify:
        try:
            notify("\n".join(lines))
        except Exception:  # noqa: BLE001
            logging.exception("worldguard: тревога не ушла")


FULL_EVERY = 7 * 86400  # полный проход раз в неделю, иначе — только изменённое с прошлой проверки
MARGIN = 600            # запас по времени к прошлой проверке


def _state_path(cfg):
    base = cfg.get("base_dir", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "logs", "worldguard_state.json")


def _load_state(cfg):
    try:
        with io.open(_state_path(cfg), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(cfg, st):
    p = _state_path(cfg)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with io.open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(p + ".tmp", p)
    except OSError as e:
        logging.warning("worldguard: состояние не записано: %s", e)


def check_before_start(cfg, reason=""):
    """Скан + починка перед стартом мира. Ничего не делает, если мир уже работает.
    Не бросает. -> {"bad": [...], "fixed": [...], "failed": [...]} или None."""
    try:
        enabled, auto = _guard_cfg(cfg)
        if not enabled:
            return None
        world_dir = players.find_world_dir(cfg)
        if not world_dir:
            return None
        if world_active(cfg, world_dir):
            logging.info("worldguard: мир уже работает — проверку %s пропускаю", reason)
            return None
        t0 = time.time()
        st = _load_state(cfg)
        full = st.get("world") != world_dir or t0 - (st.get("full") or 0) > FULL_EVERY
        since = None if full else (st.get("last") or 0) - MARGIN
        bad = scan(world_dir, since=since)
        logging.info("worldguard: проверка %s (%s) — битых файлов %d (%.1f с)", reason,
                     "полная" if full else "с %s" % datetime.fromtimestamp(since).strftime("%d.%m %H:%M"),
                     len(bad), time.time() - t0)
        fixed, failed = [], []
        if bad:
            logging.warning("worldguard: файлы из нулей: %s", ", ".join(bad))
            fixed, failed = repair(cfg, world_dir, bad) if auto else ([], [])
            _alert(cfg, fixed, failed, bad)
        if not failed and (auto or not bad):  # оставшиеся битыми — пусть попадут и в следующую проверку
            st.update({"world": world_dir, "last": t0})
            if full:
                st["full"] = t0
            _save_state(cfg, st)
        return {"bad": bad, "fixed": fixed, "failed": failed}
    except Exception:  # noqa: BLE001
        logging.exception("worldguard: ошибка проверки")
        return None


if __name__ == "__main__":  # ручной прогон: python worldguard.py — только скан, без починки
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    import common
    c = common.load_config()
    wd = players.find_world_dir(c)
    print("мир:", wd)
    print("мир работает:", world_active(c, wd))
    t = time.time()
    b = scan(wd)
    print("битых: %d за %.1f с" % (len(b), time.time() - t))
    arch = _archives(wd)
    zc = {}
    for r in b:
        f = _find_copy(r, arch, zc)
        print(" ", r, "->", ("%s %s" % (os.path.basename(f[0]), f[1].date_time)) if f else "НЕТ ЦЕЛОЙ КОПИИ")
