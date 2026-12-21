"""Настройки и счётчики Chatik. Статистика в диалоги Codex не передаётся."""

import logging
import re
from datetime import datetime, timedelta, timezone

from codex_cli import cli_info

TITLES = {"model": "Модель Telegram", "effort": "Усилие Telegram", "style": "Длина ответа Telegram",
          "voice_model": "Модель Станции", "voice_effort": "Усилие Станции"}
RULES_LIMIT = 1800
LENGTH = {"auto": "По ситуации", "short": "Кратко", "long": "Подробно"}
EFFORT = {"minimal": "Минимальное", "low": "Низкое", "medium": "Среднее",
          "high": "Высокое", "xhigh": "Очень высокое", "max": "Максимальное"}


def setup(db):
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # Один раз переносим действующие настройки в независимый профиль Станции.
        current = settings(db)
        db.executemany("INSERT OR IGNORE INTO settings VALUES (?,?)",
                       [("voice_model", current["model"]), ("voice_effort", current["effort"])])
        db.execute("""CREATE TABLE IF NOT EXISTS usage (
            uid INTEGER, folder TEXT, messages INTEGER NOT NULL, tokens INTEGER,
            PRIMARY KEY (uid, folder))""")


def record(db, uid, folder, tokens):
    # Codex присылает накопленный итог диалога. Сложение итогов завысило бы расход.
    db.execute("""INSERT INTO usage VALUES (?,?,1,?)
        ON CONFLICT(uid,folder) DO UPDATE SET messages=messages+1,
        tokens=coalesce(excluded.tokens,tokens)""", (uid, folder, tokens))


def _all_settings(db):
    return {"model": "gpt-6.1-terra", "effort": "low", "style": "auto",
            **dict(db.execute("SELECT key,value FROM settings"))}


def settings(db, *, voice=False):
    opts = _all_settings(db)
    for key in ("model", "effort"):
        station = opts.pop("voice_" + key, opts[key])
        if voice:
            opts[key] = station
    return opts


def models(cwd):
    result = {}
    for item in cli_info(cwd, "model/list")["data"]:
        name = item["model"]
        # У бота один исполнитель и тайм-аут 10 минут. Многоагентные и длительные режимы не предлагаем.
        levels = [v["reasoningEffort"] for v in item["supportedReasoningEfforts"]
                  if v["reasoningEffort"] not in ("persistent", "ultra")]
        if not item.get("hidden") and levels and re.fullmatch(r"[a-z0-9._-]{1,50}", name):
            result[name] = levels
    if not result:
        raise ValueError("No compatible models")
    return result


def button(label, data):
    return {"text": label, "callback_data": data}


def save_rules(db, text):
    if settings(db).get("rules", "") == text:
        return
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('rules',?)", (text,))
        db.execute("UPDATE dialogs SET rules_dirty=1 WHERE thread IS NOT NULL")


def rules_panel(text, rows):
    return {"text": text, "reply_markup": {"inline_keyboard": rows},
            "link_preview_options": {"is_disabled": True}}


def rules_preview(text, ticket):
    if text:
        question = "Сохранить эти правила для всех аккаунтов?\n\n" + text
        label = "Сохранить"
    else:
        question = ("Сбросить общие правила для всех аккаунтов?\n\n"
                    "Останутся встроенные инструкции Chatik. Диалоги и личная память сохранятся.")
        label = "Сбросить"
    return rules_panel(question, [[button(label, "rules_save:" + ticket), button("Отмена", "rules")]])


def label(key, value):
    if key in ("model", "voice_model"):
        return value.replace("-", " ").title().replace("Gpt ", "GPT-", 1)
    return (LENGTH if key == "style" else EFFORT).get(value, value)


def menu(db, cwd, action="home"):
    opts = _all_settings(db)
    if action == "close":
        return {"text": "Настройки закрыты. Открыть снова — /settings."}
    if action == "rules":
        rules = opts.get("rules")
        rows = [button("Изменить", "rules_edit")]
        if rules:
            rows.append(button("Сбросить", "rules_reset"))
        body = rules or "Дополнительных правил нет. Действуют встроенные инструкции Chatik."
        return rules_panel("Общие правила · все аккаунты\n\n" + body, [rows, [button("‹ Назад", "home")]])
    if action == "rules_edit":
        current = "\n\nСейчас действуют\n" + opts["rules"] if opts.get("rules") else ""
        return rules_panel(f"Пришлите полный новый текст одним сообщением до {RULES_LIMIT} символов. "
                           "Сначала я покажу его для проверки.\n\n"
                           "Правила получат все диалоги. Не включайте секреты и личные данные." + current,
                           [[button("Отмена", "rules")]])
    key, _, value = action.partition(":")
    if key in TITLES:
        prefix = "voice_" if key.startswith("voice_") else ""
        field = key.removeprefix(prefix)
        available = {} if key == "style" else models(cwd)
        choices = {"model": available, "effort": available.get(opts[prefix + "model"], []), "style": LENGTH}[field]
        if not value:
            rows = [[button(("✓ " if item == opts[key] else "") + label(key, item), f"{key}:{item}")]
                    for item in choices]
            rows.append([button("‹ Назад", "home")])
            return {"text": TITLES[key] + " · со следующего запроса.",
                    "reply_markup": {"inline_keyboard": rows}}
        if value not in choices:
            raise ValueError("Invalid choice")
        changes = {key: value}
        effort = prefix + "effort"
        if field == "model" and opts[effort] not in available[value]:
            changes[effort] = available[value][0]
        with db:
            db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)", changes.items())
        opts.update(changes)
    rows = [[button(f"{title} · {label(k, opts[k])}  ›", k)] for k, title in TITLES.items()]
    rows.append([button("Общие правила  ›", "rules")])
    rows.append([button("Расход", "usage"), button("Закрыть", "close")])
    return {"text": "Настройки Chatik\nМодель и усилие выбираются отдельно для Telegram и Станции. "
                    "Изменения действуют со следующего запроса. История сохраняется.",
            "reply_markup": {"inline_keyboard": rows}}


def number(n):
    return f"{n:,}".replace(",", " ")


def weekly_limit(cwd):
    try:
        limits = cli_info(cwd, "account/rateLimits/read")["rateLimits"]
        for key in ("primary", "secondary"):
            window = limits.get(key) or {}
            if window.get("windowDurationMins") != 7 * 24 * 60:
                continue
            used = window.get("usedPercent")
            if used is None or not 0 <= used <= 100:
                continue
            left = f"Осталось {100 - used}% лимита"
            if not window.get("resetsAt"):
                return f"{left} · время сброса неизвестно"
            reset = datetime.fromtimestamp(window["resetsAt"], timezone(timedelta(hours=3)))
            return f"{left} · сброс {reset:%d.%m} в {reset:%H:%M} МСК"
    except Exception as exc:
        logging.warning("Лимиты недоступны. %s", type(exc).__name__)
    return "Данные о лимите сейчас недоступны."


def usage(db, ids, admin, cwd):
    data = {r[0]: r[1:] for r in db.execute("""SELECT uid,count(*),sum(messages),
            coalesce(sum(tokens),0),count(*)-count(tokens) FROM usage GROUP BY uid""")}
    lines = ["Chatik · за всё время", "Сообщения без команд. Токены включают контекст и ответы."]
    for uid in sorted(ids | data.keys(), key=lambda i: (i != admin, i)):
        chats, messages, tokens, missing = data.get(uid, (0, 0, 0, 0))
        tag = " · админ" if uid == admin else (" · вне списка" if uid not in ids else "")
        lines += ["", f"{uid}{tag}", f"Чатов {chats} · сообщений {messages} · токенов {number(tokens)}"]
        if missing:
            lines.append(f"Чатов без данных о токенах — {missing}")
    lines += ["", f"Всего токенов Chatik — {number(sum(row[2] for row in data.values()))}",
              "", weekly_limit(cwd)]
    return "\n".join(lines)
