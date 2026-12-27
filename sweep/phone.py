"""Подтверждение с телефона через ntfy (приложение ntfy, сервер ntfy.sh или свой).

Без GTK. Выключено, пока пользователь не включит. Порядок такой:
1. на телефон приходит список файлов и две кнопки: «В корзину» или «Перенести» и «Не сейчас»;
2. кнопка отправляет ответ в одноразовую тему со случайным именем, ноутбук её читает;
3. ноутбук заново проверяет файлы и трогает только те, что были в списке;
4. приходит итог с кнопкой «Вернуть».

С телефона можно только переносить и класть в корзину (обратимо): ни удалить навсегда, ни
обновить систему, ни выполнить команду нельзя. Имена файлов проходят через сервер ntfy.
"""

import contextlib
import fcntl
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import act, organizer, review
from .text import human, printable

SERVER = "https://ntfy.sh"
TOPIC = re.compile(r"[-_A-Za-z0-9]{1,64}")
ASK_TTL = 11 * 3600        # ntfy хранит сообщения 12 часов: позже ответ уже не прочитать
ASK_EVERY = 20 * 3600      # новый вопрос не чаще раза в день
SHOWN = 12                 # больше в одном вопросе не спрашиваем: трогаем только показанное
TEXT_BYTES = 3000          # сообщение ntfy до 4096 байт, иначе оно станет вложением
DECLINED = 1000            # сколько отказов «Не сейчас» помнить
TITLES = {act.TRASH: ("Убрать в корзину?", "В корзину"),
          act.MOVE: ("Разложить по папкам?", "Перенести")}


class PhoneError(Exception):
    """Нет связи с ntfy или настройка не подходит."""


# --- настройка и вопросы: ~/.config/system-sweep/phone.json (0600) --------------

def config_file(paths):
    return paths.home / ".config/system-sweep/phone.json"


def load(paths):
    try:
        data = json.loads(config_file(paths).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(paths, **changes):
    """Пишет через временный файл: тема ntfy работает как пароль, поэтому 0600."""
    data = {**load(paths), **changes}
    target = config_file(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    fresh = target.with_name(target.name + ".new")
    fresh.unlink(missing_ok=True)
    with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
              encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False)
    os.replace(fresh, target)
    return data


@contextlib.contextmanager
def locked(paths):
    """Окно и консоль не отвечают на один вопрос дважды."""
    target = config_file(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target.with_name("phone.lock"), "w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def ready(cfg):
    return bool(TOPIC.fullmatch(str(cfg.get("topic") or ""))) and bool(cfg.get("server"))


def enabled(paths):
    cfg = load(paths)
    return cfg.get("enabled") is True and ready(cfg)


def turn_on(paths, topic=None, server=None):
    """Включает; без темы берёт прежнюю или придумывает случайную."""
    cfg = load(paths)
    topic = topic or cfg.get("topic") or "sweep-" + secrets.token_hex(12)
    server = (server or cfg.get("server") or SERVER).rstrip("/")
    if not TOPIC.fullmatch(topic):
        raise PhoneError("тема ntfy: до 64 латинских букв, цифр, «-» и «_»")
    if not re.fullmatch(r"https?://[^/\s]+", server):
        raise PhoneError("сервер ntfy: адрес вида https://ntfy.sh")
    return save(paths, topic=topic, server=server, enabled=True)


def turn_off(paths):
    """Выключает и забывает вопросы: кнопки в старых уведомлениях больше ничего не сделают."""
    if load(paths):
        save(paths, enabled=False, asks=[])


# --- ntfy -----------------------------------------------------------------------

def fetch(url, data=None):
    """GET или POST JSON; возвращает текст ответа."""
    request = urllib.request.Request(url, data=data, headers={"User-Agent": "system-sweep"})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.read(1 << 20).decode("utf-8", "replace")
    except (OSError, ValueError) as exc:
        # Адрес с темой в текст ошибки не попадает.
        raise PhoneError(f"ntfy не ответил: {getattr(exc, 'reason', '') or exc}") from exc


def publish(cfg, title, message, buttons=(), http=fetch):
    """Уведомление на телефон. buttons: (надпись, тема ответа, слово)."""
    body = {"topic": cfg["topic"], "title": title, "message": message, "tags": ["broom"]}
    if buttons:
        body["actions"] = [{"action": "http", "label": text, "method": "POST",
                            "url": f"{cfg['server']}/{reply}", "body": word, "clear": True}
                           for text, reply, word in buttons]
    http(cfg["server"], json.dumps(body, ensure_ascii=False).encode())


def answers(cfg, asks, http=fetch):
    """{тема ответа: «yes» или «no»} по вопросам, на которые уже ответили."""
    if not asks:
        return {}
    topics = ",".join(ask["reply"] for ask in asks)
    found = {}
    for line in http(f"{cfg['server']}/{topics}/json?poll=1&since=all").splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("event") == "message" \
                and data.get("message") in ("yes", "no"):
            found.setdefault(data.get("topic"), data["message"])  # считается первый ответ
    return found


# --- вопросы --------------------------------------------------------------------

def live(cfg, now):
    asks = cfg.get("asks")
    return [a for a in asks if isinstance(a, dict) and a.get("reply")
            and 0 <= now - a.get("sent", 0) < ASK_TTL] if isinstance(asks, list) else []


def poll_due(paths, now=None):
    """Пора ли смотреть ответы: первые 15 минут каждый раз, потом раз в минуту."""
    now = time.time() if now is None else now
    cfg = load(paths)
    if cfg.get("enabled") is not True:
        return False
    asks = live(cfg, now)
    if not asks:
        return False
    return now - max(a["sent"] for a in asks) < 900 or int(now) % 60 < 20


def key(tip):
    return [str(tip.path), tip.size, tip.action, str(tip.target or "")]


def candidates(found, home, declined=()):
    """Что можно спросить: советы и готовые скриншоты, кроме «посмотреть самому», проектов
    и того, на что уже ответили «Не сейчас»."""
    declined = {tuple(k) for k in declined}
    tips = [t for t in found.tips if t.action != "look"]
    seen = {t.path for t in tips}
    tips += [t for t in map(act.shot_tip, found.screens.shots) if t and t.path not in seen]
    return [t for t in tips if not act.problem(t, home) and tuple(key(t)) not in declined]


def question(tips, home, kind, config=None):
    """Текст вопроса и советы, которые в него поместились."""
    plan = act.build([t for t in tips if act.group(t) == kind], home, config)
    chosen, lines, used = [], [], 0
    for path in plan.paths():
        tip = plan.tips[path]
        mark = " ⇄" if path in plan.phone else ""
        where = f" → {printable(tip.target.name)}" if kind == act.MOVE else ""
        line = f"• {printable(path.name)} ({human(tip.size)}){where}{mark}\n   {printable(tip.reason)}"
        used += len(line.encode()) + 1
        if len(chosen) == SHOWN or used > TEXT_BYTES:
            break
        chosen.append(tip)
        lines.append(line)
    if not chosen:
        return "", []
    head = f"{act.files(len(chosen))}, {human(sum(t.size for t in chosen))}:"
    rest = plan.count() - len(chosen)
    if rest:
        lines.append(f"Ещё {rest} спрошу после этих.")
    if any(t.path in plan.phone for t in chosen):
        lines.append("⇄ пропадёт и с телефона. Вернуть можно.")
    return "\n".join([head, *lines]), chosen


def _ask(paths, cfg, kind, title, text, buttons, http, now, **data):
    reply = secrets.token_hex(20)  # случайная тема ответа и есть одноразовый пароль
    # Сначала запоминаем, потом отправляем: ответ не придёт на неизвестный вопрос.
    asks = live(load(paths), now) + [{"kind": kind, "reply": reply, "sent": now, **data}]
    save(paths, asks=asks)
    try:
        publish(cfg, title, text, [(label, reply, word) for label, word in buttons], http)
    except PhoneError:
        save(paths, asks=[a for a in live(load(paths), now) if a["reply"] != reply])
        raise


def offer(paths, found, http=fetch, now=None, kinds=(act.TRASH, act.MOVE), config=None):
    """Спрашивает на телефоне. Прежние вопросы того же вида отменяются. Сколько отправлено."""
    now = time.time() if now is None else now
    cfg, sent = load(paths), 0
    tips = candidates(found, paths.home, cfg.get("declined") or ())
    for kind in kinds:
        save(paths, asks=[a for a in live(load(paths), now) if a["kind"] != kind])
        text, chosen = question(tips, paths.home, kind, config)
        if not chosen:
            continue
        title, yes = TITLES[kind]
        _ask(paths, cfg, kind, title, text, [(yes, "yes"), ("Не сейчас", "no")], http, now,
             items=[key(t) for t in chosen])
        sent += 1
    return sent


def _decline(paths, ask):
    old = load(paths).get("declined") or []
    save(paths, declined=(old + (ask.get("items") or []))[-DECLINED:])


def _perform(paths, ask, build, config, **kwargs):
    """Свежая проверка и действие только над показанными файлами. (текст, партия или None)."""
    found = build(paths.home)
    fresh = {tuple(key(t)): t for t in candidates(found, paths.home)}
    wanted = [tuple(k) for k in ask.get("items") or [] if isinstance(k, list)]
    tips = [fresh[k] for k in wanted if k in fresh]
    gone = len(wanted) - len(tips)
    if tips:
        plan = act.build(tips, paths.home, config)
        batch, ok, failed = act.execute(plan, paths, **kwargs) if plan.count() else (None, [], [])
        text = act.result_text(plan, ok, failed)
    else:
        batch, ok, text = None, [], "Ничего не сделано."
    if gone:
        text += f"\nИзменились после вопроса, не тронуты: {gone}"
    return text, batch if ok else None, found


def collect(paths, http=fetch, build=review.build, now=None, config=None, **kwargs):
    """Читает ответы и выполняет разрешённое. Возвращает тексты итогов для уведомлений."""
    now = time.time() if now is None else now
    texts = []
    with locked(paths):
        cfg = load(paths)
        if cfg.get("enabled") is not True or not ready(cfg):
            return texts
        asks = live(cfg, now)
        if len(asks) != len(cfg.get("asks") or []):
            save(paths, asks=asks)
        replies = answers(cfg, asks, http)
        for ask in [a for a in asks if a["reply"] in replies]:
            # Вопрос гасится до действия: второй раз тот же ответ не сработает.
            save(paths, asks=[a for a in live(load(paths), now) if a["reply"] != ask["reply"]])
            if replies[ask["reply"]] == "no":
                _decline(paths, ask)
                continue
            try:
                if ask["kind"] == "undo":
                    back, left = act.undo(paths, ask.get("batch"))
                    _decline(paths, ask)  # раз вернули, завтра о тех же файлах не спрашиваем
                    text = f"Возвращено на место: {act.files(len(back))}."
                    if left:
                        text += f"\nНе вернулось: {len(left)}"
                    batch, found = None, None
                else:
                    text, batch, found = _perform(paths, ask, build, config, **kwargs)
            except organizer.OrganizeError as exc:
                text, batch, found = f"Не получилось: {printable(exc)}", None, None
            texts.append(text)
            with contextlib.suppress(PhoneError):  # дело сделано, итог виден и на ноутбуке
                if batch:
                    _ask(paths, cfg, "undo", "Готово", text, [("Вернуть", "yes")], http, now,
                         batch=batch, items=ask["items"])
                else:
                    publish(cfg, "System Sweep", text, http=http)
                if batch and found is not None:  # не поместившееся в прошлый вопрос
                    offer(paths, build(paths.home), http, now, (ask["kind"],), config)
    return texts


def daily(paths, http=fetch, build=review.build, now=None, config=None):
    """Вопрос раз в день, если включено. Сколько вопросов отправлено."""
    now = time.time() if now is None else now
    with locked(paths):
        cfg = load(paths)
        last = cfg.get("asked")
        if cfg.get("enabled") is not True or not ready(cfg) or (
                isinstance(last, (int, float)) and 0 <= now - last < ASK_EVERY):
            return 0
        sent = offer(paths, build(paths.home), http, now, config=config)
        save(paths, asked=now)
        return sent


def ask_now(paths, http=fetch, build=review.build, now=None, config=None):
    now = time.time() if now is None else now
    with locked(paths):
        return offer(paths, build(paths.home), http, now, config=config)


def test(paths, http=fetch, wait=60, sleep=time.sleep):
    """Проверка связи в обе стороны: уведомление с кнопкой и ожидание нажатия."""
    cfg = load(paths)
    probe = {"reply": secrets.token_hex(20)}
    publish(cfg, "System Sweep: проверка", "Нажмите кнопку, ноутбук её увидит. Файлы не "
            "трогаются.", [("Проверить связь", probe["reply"], "yes")], http)
    for _ in range(max(1, wait // 4)):
        sleep(4)
        if answers(cfg, [probe], http):
            return True
    return False


def read_topic(path):
    """Сервер и тема из чужого JSON с полями ntfy_server и ntfy_topic."""
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        return data["ntfy_topic"], data.get("ntfy_server")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PhoneError(f"в файле нет ntfy_topic: {type(exc).__name__}") from exc


def subscribe_link(cfg):
    host = urllib.parse.urlsplit(cfg["server"]).netloc
    return f"ntfy://{host}/{cfg['topic']}"
