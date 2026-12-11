#!/usr/bin/env python3
"""Уведомления о резких пиках (Telegram).

Запускается после build.py, читает docs/data.json. Типы сигналов:

  spike    — дневной прирост резко выше обычного: прирост за последние сутки
             >= SPIKE_X × медиана дневных приростов за предыдущие 7 дней,
             и при этом >= SPIKE_MIN плеев/день и >= 3 шагов округления.
             (Нужно минимум 4 замера основного источника игры.) Только по данным
             YouTube: у playables.games числа отстают ~на 3 дня (dly=1 в data.json).
  breakout — новинка (<= 7 дней) обгоняет ровесников: перцентиль >= 0.97
             и >= BREAKOUT_MIN плеев. Приходит один раз на игру.

Пороги SPIKE_MIN и BREAKOUT_MIN можно переопределить переменными репозитория
(Settings → Secrets and variables → Actions → Variables) ALERT_SPIKE_MIN и
ALERT_NEW_MIN: число вида 50000, 50K или 1.5M.
  hot      — игра впервые вошла в топ-HOT_TOP по 🔥 Hot (один раз на игру
             за HOT_COOLDOWN дней).

Отдельно (--check-stale), не чаще раза в сутки на каждую проблему, пока она не уйдёт:
  - нового снимка нет больше 2 суток (сбор не работает);
  - дашборд не обновляется: упал пересчёт метрик (build.py) или docs/data.json отстаёт
    от последнего снимка. Снимки при этом могут сохраняться — без этой проверки такую
    поломку не видно (так было 10–11.12.2026: полтора дня без дашборда и уведомлений).

Повторы гасятся через data/alerts_sent.json (spike — не чаще раза в
SPIKE_COOLDOWN дней на игру).

Переменные окружения (секреты GitHub):
  TELEGRAM_BOT_TOKEN — токен бота от @BotFather
  TELEGRAM_CHAT_ID   — id чата/канала (можно несколько через запятую)
  DASHBOARD_URL      — ссылка на дашборд (для кнопок в сообщениях), опционально
Без токена — только печатает сигналы в лог/summary (dry run).
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SPIKE_X = 3.0
SPIKE_MIN = 50_000        # ALERT_SPIKE_MIN
SPIKE_COOLDOWN = 3
BREAKOUT_PEER = 0.97
BREAKOUT_MIN = 20_000     # ALERT_NEW_MIN
BREAKOUT_MAX_AGE = 7
HOT_TOP = 10
HOT_COOLDOWN = 14
MAX_PER_MESSAGE = 15
# Снимок за день D появляется днём D. Разница в 3 календарных дня — это уже больше
# 2 суток с его появления, то есть пропущено минимум два обновления источника.
STALE_DAYS = 3
RUN_URL = "https://github.com/OlegGrizzly/playables-tracker/actions/workflows/collect.yml"


def fmt(n) -> str:
    if n is None:
        return "—"
    a = abs(n)
    s = "-" if n < 0 else ""
    if a < 1e3:
        return s + str(round(a))
    if a < 1e4:
        return s + f"{a / 1e3:.1f}".rstrip("0").rstrip(".") + "K"
    if a < 1e6:
        return s + f"{round(a / 1e3)}K"
    if a < 1e7:
        return s + f"{a / 1e6:.1f}".rstrip("0").rstrip(".") + "M"
    if a < 1e9:
        return s + f"{round(a / 1e6)}M"
    return s + f"{a / 1e9:.1f}B"


def top_pct(p) -> str:
    import math
    return "—" if p is None else f"топ {max(1, math.ceil((1 - p) * 100))}%"


def env_count(name: str, default: int) -> int:
    """Порог из переменной окружения: 50000, 50K, 1.5M. Пусто или ошибка — default."""
    raw = os.environ.get(name, "").strip().replace(" ", "").replace("_", "").upper()
    if not raw:
        return default
    mult = {"K": 1_000, "M": 1_000_000}.get(raw[-1], 1)
    try:
        value = float(raw[:-1] if mult > 1 else raw) * mult
    except ValueError:
        value = -1
    if value < 0:
        print(f"⚠️  {name}={os.environ[name]!r} — не число, беру {default}", file=sys.stderr)
        return default
    return round(value)


def daily_deltas(g: dict, dates: list[str]) -> list[tuple[str, float]]:
    """[(дата, прирост в день)] по соседним замерам основного источника (с нормировкой
    на разрыв). Точки до seg — другой источник, прирост через стык ложный."""
    seg = g.get("seg", 0)
    pts = [(dates[g["off"] + i], v) for i, v in enumerate(g["s"]) if v is not None and i >= seg]
    out = []
    for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
        gap = (dt.date.fromisoformat(d1) - dt.date.fromisoformat(d0)).days
        if gap > 0:
            out.append((d1, (v1 - v0) / gap))
    return out


def detect(data: dict) -> list[dict]:
    dates = data["dates"]
    last = dates[-1]
    games = [g for g in data["games"] if not g.get("rm")]
    spike_min = env_count("ALERT_SPIKE_MIN", SPIKE_MIN)
    new_min = env_count("ALERT_NEW_MIN", BREAKOUT_MIN)
    sig = []

    for g in games:
        dd = daily_deltas(g, dates)
        if not g.get("dly") and len(dd) >= 4 and dd[-1][0] == last:
            today = dd[-1][1]
            base = [v for _, v in dd[-8:-1]]
            med = statistics.median(base)
            ref = max(med, g["q"] / 2)  # медиана 0 у больших игр из-за округления
            if today >= spike_min and today >= 3 * g["q"] and today >= SPIKE_X * ref:
                sig.append({"type": "spike", "g": g, "today": today, "base": med, "x": today / ref if ref else None})

        if (g.get("age") is not None and g["age"] <= BREAKOUT_MAX_AGE and g.get("peer") is not None
                and g["peer"] >= BREAKOUT_PEER and g["plays"] >= new_min):
            sig.append({"type": "breakout", "g": g})

    ranked = sorted((g for g in games if g.get("hot") is not None), key=lambda g: -g["hot"])
    for i, g in enumerate(ranked[:HOT_TOP]):
        sig.append({"type": "hot", "g": g, "rank": i + 1})
    return sig


def filter_new(signals: list[dict], sent: dict, today: str) -> list[dict]:
    t = dt.date.fromisoformat(today)
    out = []
    for s in signals:
        key = f"{s['type']}:{s['g']['id']}"
        prev = sent.get(key)
        if s["type"] == "breakout" and prev:
            continue
        if prev:
            days = (t - dt.date.fromisoformat(prev)).days
            if s["type"] == "spike" and days < SPIKE_COOLDOWN:
                continue
            if s["type"] == "hot" and days < HOT_COOLDOWN:
                continue
        out.append(s)
    return out


def render(signals: list[dict], data: dict, dash: str | None) -> list[str]:
    def link(g):
        name = html.escape(g["n"] or "?")
        if dash:
            return f'<a href="{html.escape(dash)}#g={urllib.parse.quote(g["id"])}">{name}</a>'
        return f'<a href="https://www.youtube.com/playables/{urllib.parse.quote(g["id"])}">{name}</a>'

    def meta(g):
        age = f"{g['age']} дн" if g.get("age") is not None else "возраст ?"
        return f"{html.escape(g.get('p') or '—')} · {html.escape(g.get('g') or '—')} · {age}"

    def rate(g):
        if g.get("lt"):
            return "<" + fmt(g.get("prec"))
        return ("≈" if g.get("est") else "") + fmt(g.get("rate"))

    # Сначала самый большой прирост: пики — за сутки, новинки — в день; Hot — по месту
    order = {"spike": lambda s: -s["today"], "breakout": lambda s: -(s["g"].get("rate") or 0),
             "hot": lambda s: s["rank"]}
    blocks = {"spike": [], "breakout": [], "hot": []}
    for s in sorted(signals, key=lambda s: (s["type"], order[s["type"]](s))):
        g = s["g"]
        if s["type"] == "spike":
            x = f"×{s['x']:.1f}" if s.get("x") else ""
            blocks["spike"].append(
                f"📈 {link(g)} — <b>+{fmt(s['today'])}</b> за сутки {x} к обычному (~{fmt(s['base'])}/д)\n"
                f"    {meta(g)} · всего {fmt(g['plays'])}")
        elif s["type"] == "breakout":
            blocks["breakout"].append(
                f"🚀 {link(g)} — <b>{rate(g)}/день</b>, всего {fmt(g['plays'])}, ровесники {top_pct(g['peer'])}\n"
                f"    {meta(g)}")
        else:
            blocks["hot"].append(
                f"🔥 #{s['rank']} {link(g)} — Hot {g['hot']:.0f}, {rate(g)}/день\n"
                f"    {meta(g)}")

    titles = {"spike": "Резкие пики", "breakout": "Новинки залетают", "hot": "Новые в топ-10 Hot"}
    msgs = []
    for k in ("spike", "breakout", "hot"):
        items = blocks[k]
        if not items:
            continue
        for i in range(0, len(items), MAX_PER_MESSAGE):
            chunk = items[i:i + MAX_PER_MESSAGE]
            head = f"<b>{titles[k]}</b> · данные на {data['updated']}"
            if len(items) > MAX_PER_MESSAGE:
                head += f" ({i // MAX_PER_MESSAGE + 1}/{(len(items) - 1) // MAX_PER_MESSAGE + 1})"
            msgs.append(head + "\n\n" + "\n".join(chunk))
    return msgs


def _send_one(token: str, chat: str, text: str, retry_429: bool = True) -> None:
    body = urllib.parse.urlencode({
        "chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.load(r)
    except urllib.error.HTTPError as exc:
        try:
            res = json.load(exc)
        except Exception:  # noqa: BLE001
            res = {"description": f"HTTP {exc.code}"}
        if exc.code == 429 and retry_429:  # Telegram просит подождать
            wait = (res.get("parameters") or {}).get("retry_after", 5)
            time.sleep(min(int(wait), 30))
            return _send_one(token, chat, text, retry_429=False)
        raise RuntimeError(res.get("description") or f"HTTP {exc.code}") from None
    if not res.get("ok"):
        raise RuntimeError(res.get("description") or "ok=false")


def send_telegram(token: str, chat_ids: list[str], text: str) -> dict[str, str]:
    """Шлёт каждому получателю отдельно: сбой одного не мешает остальным.
    Возвращает {chat_id: ошибка} для тех, кому доставить не удалось."""
    failed: dict[str, str] = {}
    for chat in chat_ids:
        try:
            _send_one(token, chat, text)
        except Exception as exc:  # noqa: BLE001 — один получатель не должен ронять рассылку
            failed[chat] = str(exc).replace(token, "***")
    return failed


def deliver(msgs: list[str], token: str, chats: list[str]) -> tuple[int, list[str]]:
    """Рассылает сообщения. -> (доставлено хотя бы одному получателю, список ошибок)."""
    delivered = 0
    errors: list[str] = []
    for i, m in enumerate(msgs, 1):
        failed = send_telegram(token, chats, m)
        if len(failed) < len(chats):
            delivered += 1
        errors += [f"сообщение {i}, чат {c}: {e}" for c, e in failed.items()]
    return delivered, errors


def notify_once_a_day(key: str, text: str, state: Path, today: dt.date, token: str,
                      chats: list[str]) -> int:
    """Шлёт предупреждение, если сегодня по ключу key ещё не слали.
    -> код выхода (1 — не всем доставлено; если никому — повторим при следующем запуске)."""
    sent = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    prev = sent.get(key)
    if prev and dt.date.fromisoformat(prev) >= today:
        print(f"«{key}»: сегодня уже предупреждали.")
        return 0
    print(text)
    if not (token and chats):
        print("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не заданы — только лог.")
        return 0
    failed = send_telegram(token, chats, text)
    for c, e in failed.items():
        print(f"Не доставлено, чат {c}: {e}")
    if len(failed) == len(chats):
        return 1  # никому не ушло — попробуем при следующем запуске
    sent[key] = today.isoformat()
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(sent, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return 1 if failed else 0


def check_stale(snap_dir: Path, state: Path, today: dt.date, token: str, chats: list[str],
                collect_outcome: str = "", dash: str = "") -> int:
    """Предупреждает, если снимков нет больше 2 суток. -> код выхода (1 — не всем доставлено)."""
    dates = sorted(p.stem for p in snap_dir.glob("*.csv"))
    if not dates:
        print("Снимков нет — проверять нечего.")
        return 0
    latest = dt.date.fromisoformat(dates[-1])
    days = (today - latest).days
    if days < STALE_DAYS:
        print(f"Данные свежие: последний снимок {latest}, прошло дней: {days}.")
        return 0

    reason = ("Сбор падает с ошибкой — недоступны оба источника (YouTube и playables.games) "
              "или они изменили формат."
              if collect_outcome == "failure" else
              "Похоже, источники не дают новых данных, или запуски по расписанию не проходят.")
    text = (f"⚠️ <b>Нет нового снимка больше 2 суток</b>\n\n"
            f"Последний снимок: {latest} ({days} дн назад).\n{reason}\n\n"
            f'<a href="{RUN_URL}">Запустить сбор вручную</a>'
            + (f' · <a href="{html.escape(dash)}">Дашборд</a>' if dash else ""))
    return notify_once_a_day("stale", text, state, today, token, chats)


def check_dashboard(data_path: Path, snap_dir: Path, state: Path, today: dt.date, token: str,
                    chats: list[str], build_outcome: str = "", run_link: str = "",
                    dash: str = "") -> int:
    """Предупреждает, что дашборд не обновляется: упал пересчёт метрик или data.json
    отстаёт от последнего снимка. -> код выхода, как у notify_once_a_day."""
    dates = sorted(p.stem for p in snap_dir.glob("*.csv"))
    try:
        updated = json.loads(data_path.read_text(encoding="utf-8"))["updated"]
    except (OSError, ValueError, KeyError, TypeError):
        updated = None
    behind = bool(dates) and (updated is None or updated < dates[-1])
    failed_build = build_outcome == "failure"
    if not (failed_build or behind):
        print(f"Дашборд свежий: данные на {updated}.")
        return 0

    cause = ("Пересчёт метрик (build.py) упал с ошибкой. " if failed_build else
             "Пересчёт метрик не обновил data.json. ")
    shown = f"данные на {updated}" if updated else "данных нет"
    latest = f", последний снимок — {dates[-1]}" if dates else ""
    text = (f"⚠️ <b>Дашборд не обновляется</b>\n\n"
            f"{cause}На сайте {shown}{latest}.\n"
            f"Снимки сохраняются, но уведомления о пиках, новинках и Hot не отправляются.\n\n"
            + (f'<a href="{html.escape(run_link)}">Лог запуска</a>' if run_link else
               f'<a href="{RUN_URL}">Запуски сбора</a>')
            + (f' · <a href="{html.escape(dash)}">Дашборд</a>' if dash else ""))
    return notify_once_a_day("dashboard", text, state, today, token, chats)


def main() -> int:
    ap = argparse.ArgumentParser(description="Уведомления о пиках")
    ap.add_argument("--data", type=Path, default=ROOT / "docs" / "data.json")
    ap.add_argument("--state", type=Path, default=ROOT / "data" / "alerts_sent.json")
    ap.add_argument("--dry-run", action="store_true", help="не отправлять и не запоминать")
    ap.add_argument("--test", action="store_true", help="отправить тестовое сообщение и выйти")
    ap.add_argument("--check-stale", action="store_true", help="предупредить, если снимков нет больше 2 суток")
    ap.add_argument("--snapshots", type=Path, default=ROOT / "data" / "snapshots")
    args = ap.parse_args()

    if args.check_stale:
        today = dt.datetime.now(dt.timezone.utc).date()
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
        dash = os.environ.get("DASHBOARD_URL", "")
        codes = [
            check_stale(args.snapshots, args.state, today, token, chats,
                        os.environ.get("COLLECT_OUTCOME", ""), dash),
            check_dashboard(args.data, args.snapshots, args.state, today, token, chats,
                            os.environ.get("BUILD_OUTCOME", ""), os.environ.get("RUN_LINK", ""), dash),
        ]
        return max(codes)

    if args.test:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
        if not token or not chats:
            print(f"Не заданы: {'TELEGRAM_BOT_TOKEN ' if not token else ''}{'TELEGRAM_CHAT_ID' if not chats else ''}")
            return 1
        data = json.loads(args.data.read_text(encoding="utf-8"))
        dash = os.environ.get("DASHBOARD_URL") or ""
        active = sum(1 for g in data["games"] if not g.get("rm"))
        failed = send_telegram(token, chats, (
            "✅ <b>Playables Tracker подключён</b>\n\n"
            f"Данные на {data['updated']}, снимков: {len(data['dates'])}, игр: {active}.\n"
            "Сюда будут приходить резкие пики, залетающие новинки и новые игры в топ-10 Hot."
            + (f'\n\n<a href="{html.escape(dash)}">Открыть дашборд</a>' if dash else "")))
        print(f"Тестовое сообщение отправлено: {len(chats) - len(failed)} из {len(chats)} чатов")
        for c, e in failed.items():
            print(f"Не доставлено, чат {c}: {e}")
        return 1 if failed else 0

    data = json.loads(args.data.read_text(encoding="utf-8"))
    sent = json.loads(args.state.read_text(encoding="utf-8")) if args.state.exists() else {}
    today = data["updated"]

    first_run = not args.state.exists()
    signals = filter_new(detect(data), sent, today)
    if first_run:
        # Первый запуск: запоминаем текущий топ и новинки без отправки, чтобы не заспамить.
        print(f"Первый запуск: {len(signals)} сигналов запомнено без отправки.")
        msgs = []
    else:
        msgs = render(signals, data, os.environ.get("DASHBOARD_URL") or None)

    for m in msgs:
        print(m, end="\n\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"\n### Сигналы: {len(signals)}\n\n" + "\n\n".join(msgs).replace("\n", "  \n") + "\n")

    if args.dry_run:
        return 0
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    errors: list[str] = []
    if msgs and token and chats:
        delivered, errors = deliver(msgs, token, chats)
        print(f"Отправлено сообщений: {delivered} из {len(msgs)}")
        for e in errors:
            print(f"Не доставлено — {e}")
        if not delivered:
            # Никто ничего не получил (например, Telegram недоступен): не запоминаем,
            # чтобы эти сигналы ушли при следующем запуске.
            print("Ни одно сообщение не доставлено — сигналы останутся на следующий запуск.")
            return 1
    elif msgs:
        print("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не заданы — только лог.")

    # Запоминаем отправленное (а также первый запуск и работу без токена — чтобы не копить).
    # При частичной доставке тоже запоминаем: иначе тот, кто получил, получит дубль.
    for s in signals:
        sent[f"{s['type']}:{s['g']['id']}"] = today
    # чистим старое
    cutoff = dt.date.fromisoformat(today) - dt.timedelta(days=60)
    sent = {k: v for k, v in sent.items() if k.startswith("breakout:") or dt.date.fromisoformat(v) >= cutoff}
    args.state.parent.mkdir(parents=True, exist_ok=True)
    args.state.write_text(json.dumps(sent, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
