#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Генератор статического сайта с официальными курсами валют ЦБ РФ.

Работает на чистой стандартной библиотеке Python (без pip install).
Каждый запуск:
  1) забирает курс на сегодня с cbr.ru,
  2) дописывает его в data/history.json,
  3) пересобирает site/ (index.html, архив по датам, sitemap.xml, rss.xml).

Запуск:
    python gen.py                 # обычное ежедневное обновление
    python gen.py --backfill 60   # дозаполнить историю за 60 дней
    python gen.py --offline       # пересобрать сайт из уже сохранённой истории
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path

BASE = Path(__file__).resolve().parent
SITE = BASE / "site"
DATA = BASE / "data"
HISTORY_FILE = DATA / "history.json"
CONFIG_FILE = BASE / "config.json"

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
USER_AGENT = "kursy-valut-static-site/1.0 (daily CBR rates builder)"

# Валюты, которые показываем крупными карточками на главной.
CARD_CODES = ["USD", "EUR", "CNY", "GBP", "TRY", "KZT", "JPY", "BYN"]

DEFAULT_CONFIG = {
    "site": {
        "name": "Курсы валют ЦБ РФ",
        "tagline": "Официальные курсы Центрального банка — обновление каждый день",
        "base_url": "https://kursy-valut.example.com",
        "custom_domain": "",
        "lang": "ru",
    },
    "ads": {"enabled": False, "head_html": "", "head": "", "top": "", "middle": "",
            "bottom": "", "body_end": ""},
    "affiliate": {"enabled": False, "title": "Полезные сервисы", "items": []},
    "verify_html": "",
    "verify_files": {},
    "metrica_id": "",
    "contacts": {"email": ""},
    "deploy": {"repo_name": "kursy-valut"},
    "indexnow_key": "",
    "backfill_days": 90,
    "archive_limit": 365,
}

MONTHS = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


# --------------------------------------------------------------------------- #
#  Конфиг и данные
# --------------------------------------------------------------------------- #

def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.exists():
        try:
            user_cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"[!] config.json содержит ошибку JSON: {exc}. Использую значения по умолчанию.")
            return cfg
        for section, value in user_cfg.items():
            if isinstance(value, dict) and isinstance(cfg.get(section), dict):
                cfg[section].update(value)
            else:
                cfg[section] = value
    return cfg


def load_history() -> dict:
    if HISTORY_FILE.exists():
        try:
            hist = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            hist.setdefault("dates", {})
            return hist
        except json.JSONDecodeError:
            print("[!] history.json повреждён, создаю заново.")
    return {"dates": {}, "updated": None}


def save_history(hist: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    hist["dates"] = dict(sorted(hist["dates"].items()))
    hist["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = json.dumps(hist, ensure_ascii=False, separators=(",", ":"))
    tmp = HISTORY_FILE.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, HISTORY_FILE)  # атомарно: файл не побьётся при выключении ПК


def http_get(url: str, timeout: int = 25) -> bytes:
    # Сначала пробуем системный curl: на Windows он заметно стабильнее urllib.
    curl = shutil.which("curl")
    if curl:
        try:
            out = subprocess.run(
                [curl, "-sS", "-L", "--fail", "-m", str(timeout),
                 "-A", USER_AGENT, url],
                capture_output=True,
                stdin=subprocess.DEVNULL,
            )
            if out.returncode == 0 and out.stdout:
                return out.stdout
            print(f"[i] curl не смог (код {out.returncode}), пробую urllib…")
        except OSError as exc:
            print(f"[i] curl не запустился ({exc}), пробую urllib…")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Не удалось получить {url}: {exc}") from exc


def parse_cbr(raw: bytes) -> tuple[date, dict]:
    text = raw.decode("cp1251", errors="replace")
    root = ET.fromstring(text)
    stamp = root.attrib.get("Date")
    day = datetime.strptime(stamp, "%d.%m.%Y").date()
    rates: dict = {}
    for node in root.findall("Valute"):
        code = (node.findtext("CharCode") or "").strip()
        if not code:
            continue
        nominal = int((node.findtext("Nominal") or "1").strip() or 1)
        value = float((node.findtext("Value") or "0").replace(",", ".").replace(" ", ""))
        if value <= 0:
            continue
        rates[code] = {
            "n": nominal,
            "v": value,
            "name": (node.findtext("Name") or "").strip(),
        }
    if not rates:
        raise RuntimeError("В ответе ЦБ РФ не оказалось курсов валют.")
    return day, rates


def fetch_for_day(day: date) -> tuple[date, dict]:
    url = f"{CBR_URL}?date_req={day.strftime('%d/%m/%Y')}"
    return parse_cbr(http_get(url))


def fetch_with_retry(day: date, attempts: int = 3) -> tuple[date, dict]:
    """Запрос курса с повторами: сеть может моргнуть, автопилот не должен сдаваться."""
    delay = 1.0
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fetch_for_day(day)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < attempts:
                print(f"[i] Повтор запроса на {day.strftime('%d.%m.%Y')} ({attempt}/{attempts}): {exc}")
                time.sleep(delay)
                delay *= 2
    raise RuntimeError(f"Курс на {day.strftime('%d.%m.%Y')} не получен: {last_exc}")


def update_history(hist: dict, backfill_days: int) -> None:
    dates = hist["dates"]
    today = date.today()
    # Запоминаем последнюю сохранённую дату ДО добавления сегодняшней,
    # иначе дыру «компьютер был выключен» не увидеть.
    previous_last = date.fromisoformat(max(dates)) if dates else None

    # 1. Сегодняшний курс (самый важный запрос).
    real_day, rates = fetch_with_retry(today)
    if real_day.isoformat() not in dates:
        dates[real_day.isoformat()] = rates
        print(f"[+] Добавлен курс на {real_day.strftime('%d.%m.%Y')} ({len(rates)} валют)")
    else:
        print(f"[=] Курс на {real_day.strftime('%d.%m.%Y')} уже есть")

    # 2. Добираем дни, пропущенные пока компьютер был выключен или без сети.
    #    ЦБ публикует курсы только по будням, поэтому выходные не запрашиваем.
    added = 0
    if previous_last and previous_last < today:
        gap = []
        cursor = previous_last + timedelta(days=1)
        while cursor < today:
            if cursor.weekday() < 5 and cursor.isoformat() not in dates:
                gap.append(cursor)
            cursor += timedelta(days=1)
        for day in gap[-250:]:  # не больше 250 запросов за один запуск
            try:
                got_day, got_rates = fetch_with_retry(day, attempts=2)
            except Exception as exc:  # noqa: BLE001
                print(f"[!] Пропуск {day.strftime('%d.%m.%Y')}: {exc}")
                continue
            if got_day.isoformat() not in dates:
                dates[got_day.isoformat()] = got_rates
                added += 1
            time.sleep(0.3)
        if gap:
            print(f"[+] Пропущенные дни: запрошено {len(gap[-250:])}, добавлено {added}")

    # 3. Первичное наполнение архива до backfill_days дней.
    if backfill_days <= 0:
        return
    have = set(dates)
    target = min(backfill_days, 400)
    if len(have) >= target:
        print(f"[=] История содержит {len(have)} дней, дозаполнение не нужно")
        return
    initial_added = 0
    offset = 1
    max_requests = target * 3 + 20
    requests = 0
    while len(have) < target and requests < max_requests:
        day = today - timedelta(days=offset)
        offset += 1
        if day.weekday() >= 5:
            continue
        requests += 1
        try:
            got_day, got_rates = fetch_with_retry(day, attempts=2)
        except Exception as exc:  # noqa: BLE001 - один день не должен ломать весь запуск
            print(f"[!] Пропуск {day.strftime('%d.%m.%Y')}: {exc}")
            continue
        if got_day.isoformat() not in have:
            dates[got_day.isoformat()] = got_rates
            have.add(got_day.isoformat())
            initial_added += 1
        time.sleep(0.3)  # бережём чужой сервер
    if initial_added:
        print(f"[+] Дозаполнено дней: {initial_added} (всего {len(have)})")


# --------------------------------------------------------------------------- #
#  Форматирование
# --------------------------------------------------------------------------- #

def rub(value: float, digits: int = 4) -> str:
    """1234.5 -> '1 234,5000' (русский формат)."""
    text = f"{value:,.{digits}f}"
    return text.replace(",", " ").replace(".", ",").replace(" ", " ")


def per_unit(item: dict) -> float:
    return item["v"] / item["n"]


def russian_date(day: date) -> str:
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def russian_short(day: date) -> str:
    return f"{day.day:02d}.{day.month:02d}.{day.year}"


def pretty_code(item: dict) -> str:
    return f"{item['n']} {item.get('_code', '')}".strip()


def delta_html(cur: float, prev: float | None, digits: int = 4) -> str:
    if prev is None or prev == 0:
        return '<span class="delta flat">—</span>'
    diff = cur - prev
    pct = diff / prev * 100
    if abs(diff) < 1e-9:
        return '<span class="delta flat">0,00 %</span>'
    cls = "up" if diff > 0 else "down"
    arrow = "▲" if diff > 0 else "▼"
    return (
        f'<span class="delta {cls}">{arrow} {rub(abs(diff), digits)} '
        f'({abs(pct):.2f} %)</span>'
    )


# --------------------------------------------------------------------------- #
#  Рендер
# --------------------------------------------------------------------------- #

CSS = """
:root{--bg:#f6f7fb;--card:#ffffff;--ink:#14171f;--muted:#5d6475;--line:#e3e6ee;
--accent:#1f5eff;--up:#c62828;--down:#128a3a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.55 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1020px;margin:0 auto;padding:0 16px}
header.site{background:#fff;border-bottom:1px solid var(--line)}
header.site .wrap{display:flex;flex-wrap:wrap;gap:8px 20px;align-items:baseline;padding-top:14px;padding-bottom:14px}
header.site .brand{font-weight:700;font-size:18px;color:var(--ink)}
header.site .tag{color:var(--muted);font-size:13px}
main{padding:24px 0 40px}
h1{font-size:26px;line-height:1.25;margin:0 0 8px}
h2{font-size:19px;margin:32px 0 12px}
.lede{color:var(--muted);margin:0 0 20px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.card .code{font-size:13px;letter-spacing:.04em;text-transform:uppercase}
.card .code a{color:var(--muted);text-decoration:none}
.card .code a:hover{color:var(--accent);text-decoration:underline}
.card .val{font-size:22px;font-weight:700;margin:4px 0 2px;font-variant-numeric:tabular-nums}
.card .nom{font-size:12px;color:var(--muted)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);
border-radius:12px;overflow:hidden;font-variant-numeric:tabular-nums}
th,td{padding:9px 12px;border-bottom:1px solid var(--line);text-align:right;font-size:14px}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
th{background:#f0f2f8;font-weight:600;font-size:13px;color:var(--muted)}
tbody tr:last-child td{border-bottom:none}
tbody tr:hover{background:#fafbff}
.delta{font-size:13px;white-space:nowrap}
.delta.up{color:var(--up)}
.delta.down{color:var(--down)}
.delta.flat{color:var(--muted)}
.conv{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.conv .row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.conv input,.conv select{font:inherit;padding:9px 10px;border:1px solid var(--line);
border-radius:9px;background:#fff;color:var(--ink)}
.conv input{width:180px}
.conv .swap{cursor:pointer;border:1px solid var(--line);background:#fff;border-radius:9px;
padding:9px 12px;font:inherit}
.chart{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.chart svg{display:block;width:100%;height:170px}
.legend{font-size:13px;color:var(--muted);margin-top:6px}
.ad{margin:20px 0;min-height:0}
.aff{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.aff ul{margin:0;padding-left:18px}
.aff li{margin:6px 0}
.aff-note{color:var(--muted);font-size:13px;margin:0 0 12px}
.offers{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.offer{background:#fafbff;border:1px solid var(--line);border-radius:10px;padding:14px;display:flex;flex-direction:column;gap:8px}
.offer-badge{align-self:flex-start;background:#eef3ff;color:var(--accent);font-size:12px;font-weight:600;border-radius:6px;padding:2px 8px}
.offer-name{font-weight:600;font-size:16px}
.offer-note{color:var(--muted);font-size:13px;margin:0;flex:1}
.offer-btn{display:inline-block;text-align:center;background:var(--accent);color:#fff;border-radius:8px;padding:8px 12px;font-weight:600;font-size:14px}
.offer-btn:hover{text-decoration:none;opacity:.92}
.arch{display:flex;flex-wrap:wrap;gap:8px;list-style:none;padding:0;margin:0}
.arch a{display:inline-block;background:#fff;border:1px solid var(--line);border-radius:8px;
padding:6px 10px;font-size:14px;color:var(--ink)}
.arch a:hover{border-color:var(--accent);color:var(--accent);text-decoration:none}
footer.site{border-top:1px solid var(--line);background:#fff;color:var(--muted);font-size:13px}
footer.site .wrap{padding:18px 16px}
.foot-links{margin-top:8px}
.doc{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 22px}
.doc h2{margin-top:22px}
.doc ul{padding-left:20px}
.doc li{margin:6px 0}
.pager{display:flex;justify-content:space-between;gap:12px;margin:18px 0}
@media(max-width:640px){
 h1{font-size:21px}
 table{font-size:13px}
 th,td{padding:8px 8px}
 th:nth-child(3),td:nth-child(3){display:none}
 header.site .tag{display:none}
}
"""

CONVERTER_JS = """
(function(){
  var data = document.getElementById('rates-data');
  if(!data) return;
  var rates = JSON.parse(data.textContent);
  var amount = document.getElementById('conv-amount');
  var code = document.getElementById('conv-code');
  var out = document.getElementById('conv-out');
  var dir = document.getElementById('conv-dir');
  function calc(){
    var v = parseFloat(String(amount.value).replace(',', '.'));
    if(isNaN(v)){ out.textContent = '—'; return; }
    var r = rates[code.value];
    if(!r){ out.textContent = '—'; return; }
    var per = r.v / r.n;
    var res = dir.value === 'to_rub' ? v * per : v / per;
    out.textContent = res.toLocaleString('ru-RU', {maximumFractionDigits: 4}) +
      (dir.value === 'to_rub' ? ' \\u20BD' : ' ' + code.value);
  }
  amount.addEventListener('input', calc);
  code.addEventListener('change', calc);
  dir.addEventListener('change', calc);
  document.getElementById('conv-swap').addEventListener('click', function(){
    dir.value = dir.value === 'to_rub' ? 'from_rub' : 'to_rub';
    calc();
  });
  calc();
})();
"""


def sparkline(history_dates: list[str], code: str, label: str) -> str:
    points = []
    for stamp in history_dates:
        item = (HISTORY_CACHE["dates"].get(stamp) or {}).get(code)
        if item:
            points.append((stamp, per_unit(item)))
    if len(points) < 2:
        return ""
    values = [p[1] for p in points]
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    width, height, pad = 600.0, 150.0, 10.0
    step = (width - pad * 2) / (len(points) - 1)
    coords = []
    for idx, (_, val) in enumerate(points):
        x = pad + step * idx
        y = height - pad - (val - lo) / span * (height - pad * 2)
        coords.append(f"{x:.1f},{y:.1f}")
    first, last = points[0][0], points[-1][0]
    color = "#c62828" if values[-1] > values[0] else "#128a3a"
    return f"""
<section class="chart">
  <h2 style="margin-top:0">{escape(label)}: динамика за {len(points)} дн.</h2>
  <svg viewBox="0 0 {width:.0f} {height:.0f}" preserveAspectRatio="none" role="img"
       aria-label="График курса {escape(code)}">
    <polyline fill="none" stroke="{color}" stroke-width="2.5"
      points="{' '.join(coords)}" vector-effect="non-scaling-stroke"/>
  </svg>
  <div class="legend">{russian_short(date.fromisoformat(first))} — {rub(values[0])} ₽ ·
  {russian_short(date.fromisoformat(last))} — {rub(values[-1])} ₽ ·
  минимум {rub(lo)} ₽ · максимум {rub(hi)} ₽</div>
</section>"""


HISTORY_CACHE: dict = {}


def metrica_snippet(cfg: dict) -> str:
    """Код счётчика Яндекс Метрики — добавляется, если в config.json задан metrica_id."""
    mid = str(cfg.get("metrica_id") or "").strip()
    if not mid.isdigit():
        return ""
    return f"""<!-- Yandex.Metrica counter -->
<script type="text/javascript">
(function(m,e,t,r,i,k,a){{m[i]=m[i]||function(){{(m[i].a=m[i].a||[]).push(arguments)}};
m[i].l=1*new Date();
for (var j = 0; j < document.scripts.length; j++) {{if (document.scripts[j].src === r) {{ return; }}}}
k=e.createElement(t),a=e.getElementsByTagName(t)[0],k.async=1,k.src=r,a.parentNode.insertBefore(k,a)}})
(window, document, "script", "https://mc.yandex.ru/metrika/tag.js", "ym");
ym({mid}, "init", {{clickmap:true, trackLinks:true, accurateTrackBounce:true, webvisor:true}});
</script>
<noscript><div><img src="https://mc.yandex.ru/watch/{mid}" style="position:absolute; left:-9999px;" alt=""></div></noscript>
<!-- /Yandex.Metrica counter -->"""


def head_block(cfg: dict, title: str, description: str, canonical: str, base: str = "") -> str:
    site = cfg["site"]
    ads = cfg["ads"]
    parts = []
    verify_html = str(cfg.get("verify_html") or "").strip()
    if verify_html:
        parts.append(verify_html)
    if ads.get("enabled"):
        for key in ("head_html", "head"):
            code = str(ads.get(key) or "").strip()
            if code:
                parts.append(code)
    head_extra = "\n".join(parts)
    metrica = metrica_snippet(cfg)
    return f"""<!doctype html>
<html lang="{escape(site.get('lang', 'ru'))}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<meta name="description" content="{escape(description)}">
<link rel="canonical" href="{escape(canonical)}">
<meta property="og:type" content="website">
<meta property="og:title" content="{escape(title)}">
<meta property="og:description" content="{escape(description)}">
<link rel="alternate" type="application/rss+xml" title="RSS" href="{base}rss.xml">
<link rel="stylesheet" href="{base}assets/style.css">
{head_extra}
{metrica}</head>"""


def site_header(cfg: dict, base: str = "") -> str:
    site = cfg["site"]
    return f"""<header class="site"><div class="wrap">
  <a class="brand" href="{base}index.html">{escape(site['name'])}</a>
  <span class="tag">{escape(site.get('tagline', ''))}</span>
</div></header>"""


def site_footer(cfg: dict, last_date: str, base: str = "") -> str:
    return f"""<footer class="site"><div class="wrap">
  Источник данных: официальные курсы ЦБ РФ (cbr.ru). Данные обновляются автоматически
  каждый рабочий день. Сайт носит информационный характер и не является инвестиционной
  рекомендацией или офертой.
  {'Последнее обновление: ' + escape(last_date) + '.' if last_date else ''}
  <div class="foot-links"><a href="{base}about.html">О сайте</a> ·
  <a href="{base}privacy.html">Политика конфиденциальности</a></div>
</div></footer>{ad_body_end(cfg)}"""


def ad_body_end(cfg: dict) -> str:
    """Код, который ставится перед </body> (попапы, push-уведомления, баннеры сетей)."""
    ads = cfg["ads"]
    if not ads.get("enabled"):
        return ""
    code = str(ads.get("body_end") or "").strip()
    return f"\n{code}" if code else ""


def ad_slot(cfg: dict, key: str) -> str:
    ads = cfg["ads"]
    if not ads.get("enabled"):
        return f"<!-- рекламный слот: {key} (включите ads.enabled в config.json) -->"
    code = (ads.get(key) or "").strip()
    if not code:
        return f"<!-- рекламный слот: {key} пуст -->"
    return f'<div class="ad ad-{key}">{code}</div>'


def affiliate_enabled(cfg: dict) -> bool:
    aff = cfg.get("affiliate") or {}
    return bool(aff.get("enabled")) and bool(aff.get("items"))


def affiliate_block(cfg: dict) -> str:
    aff = cfg["affiliate"]
    if not affiliate_enabled(cfg):
        return ""
    cards = []
    for item in aff["items"]:
        name = escape(str(item.get("name", "")))
        url = escape(str(item.get("url", "#")))
        note = escape(str(item.get("note", "")))
        cta = escape(str(item.get("cta") or "Подробнее"))
        badge = escape(str(item.get("badge", "")))
        badge_html = f'<span class="offer-badge">{badge}</span>' if badge else ""
        note_html = f'<p class="offer-note">{note}</p>' if note else ""
        cards.append(
            f'<div class="offer">{badge_html}'
            f'<div class="offer-name">{name}</div>{note_html}'
            f'<a class="offer-btn" href="{url}" rel="sponsored nofollow" target="_blank">{cta}</a></div>'
        )
    disclaimer = escape(str(aff.get("disclaimer") or
                             "Партнёрские предложения. Условия и тарифы — на сайтах сервисов."))
    return f"""<section class="aff">
  <h2 style="margin-top:0">{escape(aff.get('title', 'Полезные сервисы'))}</h2>
  <p class="aff-note">{disclaimer}</p>
  <div class="offers">{''.join(cards)}</div>
</section>"""


def rates_table(day: str, prev_day: str | None, base: str = "") -> str:
    rates = HISTORY_CACHE["dates"][day]
    prev = HISTORY_CACHE["dates"].get(prev_day or "", {})
    rows = []
    for code in sorted(rates):
        item = rates[code]
        prev_item = prev.get(code)
        change = delta_html(per_unit(item), per_unit(prev_item) if prev_item else None)
        rows.append(
            "<tr>"
            f'<td><a href="{base}currency/{escape(code)}.html">{escape(code)}</a></td>'
            f"<td>{escape(item['name'])}</td>"
            f"<td>{item['n']}</td>"
            f"<td>{rub(item['v'])}</td>"
            f"<td>{rub(per_unit(item), 6)}</td>"
            f"<td>{change}</td>"
            "</tr>"
        )
    return f"""<table>
  <thead><tr>
    <th>Код</th><th>Валюта</th><th>Номинал</th><th>Курс за номинал, ₽</th>
    <th>Курс за 1, ₽</th><th>Изменение</th>
  </tr></thead>
  <tbody>{''.join(rows)}</tbody>
</table>"""


def build_index(cfg: dict, day: str, prev_day: str | None, history_dates: list[str]) -> str:
    rates = HISTORY_CACHE["dates"][day]
    prev = HISTORY_CACHE["dates"].get(prev_day or "", {})
    when = date.fromisoformat(day)
    title = f"Курс валют ЦБ РФ на {russian_date(when)} — официальные курсы"
    description = (
        f"Официальные курсы валют Центрального банка РФ на {russian_date(when)}: "
        f"доллар, евро, юань и ещё {max(len(rates) - 3, 0)} валют. Таблица, конвертер и история."
    )
    canonical = cfg["site"]["base_url"].rstrip("/") + "/"

    cards = []
    for code in CARD_CODES:
        item = rates.get(code)
        if not item:
            continue
        prev_item = prev.get(code)
        cards.append(f"""  <div class="card">
    <div class="code"><a href="currency/{escape(code)}.html">{escape(code)}</a></div>
    <div class="val">{rub(item['v'], 2)} ₽</div>
    <div class="nom">за {item['n']} {escape(code)} · {delta_html(item['v'], prev_item['v'] if prev_item else None, 2)}</div>
  </div>""")

    rates_json = json.dumps(
        {c: {"n": v["n"], "v": v["v"]} for c, v in sorted(rates.items())},
        ensure_ascii=False,
    )
    options = "".join(
        f'<option value="{escape(c)}">{escape(c)} — {escape(rates[c]["name"])}</option>'
        for c in sorted(rates)
    )

    chart = sparkline(history_dates[-30:], "USD", "Доллар США (USD)") or sparkline(
        history_dates[-30:], "EUR", "Евро (EUR)"
    )

    archive_items = "".join(
        f'<li><a href="archive/{stamp}.html">{russian_short(date.fromisoformat(stamp))}</a></li>'
        for stamp in sorted(history_dates, reverse=True)[:30]
    )
    currency_items = "".join(
        f'<li><a href="currency/{escape(c)}.html">{escape(rates[c]["name"])} ({escape(c)})</a></li>'
        for c in sorted(rates)
    )
    weekday = WEEKDAYS[when.weekday()]

    return f"""{head_block(cfg, title, description, canonical, "")}
<body>
{site_header(cfg, "")}
<main><div class="wrap">
  <h1>Курс валют ЦБ РФ на {russian_date(when)}</h1>
  <p class="lede">Официальные курсы Центрального банка Российской Федерации на {russian_date(when)}
  ({weekday}). Всего валют в выгрузке: {len(rates)}.</p>

  {ad_slot(cfg, 'top')}

  <div class="cards">
{chr(10).join(cards)}
  </div>

  <h2>Конвертер валют</h2>
  <section class="conv">
    <div class="row">
      <input id="conv-amount" type="text" inputmode="decimal" value="100" aria-label="Сумма">
      <select id="conv-dir" aria-label="Направление">
        <option value="to_rub">валюта → рубли</option>
        <option value="from_rub">рубли → валюта</option>
      </select>
      <select id="conv-code" aria-label="Валюта">
        {options}
      </select>
      <button class="swap" id="conv-swap" type="button">⇄</button>
      <strong id="conv-out">—</strong>
    </div>
    <div class="legend">Расчёт по курсу ЦБ РФ на {russian_date(when)}. Курс валюты с номиналом 100
    пересчитывается автоматически на 1 единицу.</div>
  </section>

  {chart}

  {ad_slot(cfg, 'middle')}

  <h2>Все курсы на {russian_date(when)}</h2>
  {rates_table(day, prev_day)}

  <h2>Курсы всех валют</h2>
  <ul class="arch">{currency_items}</ul>

  {ad_slot(cfg, 'bottom')}

  {affiliate_block(cfg)}

  <h2>Архив курсов</h2>
  <ul class="arch">{archive_items}</ul>
</div></main>
{site_footer(cfg, day, "")}
<script id="rates-data" type="application/json">{rates_json}</script>
<script src="assets/app.js" defer></script>
</body>
</html>
"""


def build_archive(cfg: dict, day: str, prev_day: str | None, next_day: str | None) -> str:
    when = date.fromisoformat(day)
    title = f"Курс валют ЦБ РФ на {russian_date(when)} — архив"
    description = f"Курсы валют ЦБ РФ на {russian_date(when)}: полная таблица официальных курсов."
    canonical = f"{cfg['site']['base_url'].rstrip('/')}/archive/{day}.html"
    pager = ['<a href="../index.html">← Курсы на сегодня</a>']
    if prev_day:
        pager.append(f'<a href="{prev_day}.html">← {russian_short(date.fromisoformat(prev_day))}</a>')
    if next_day:
        pager.append(f'<a href="{next_day}.html">{russian_short(date.fromisoformat(next_day))} →</a>')
    return f"""{head_block(cfg, title, description, canonical, "../")}
<body>
{site_header(cfg, "../")}
<main><div class="wrap">
  <h1>Курс валют ЦБ РФ на {russian_date(when)}</h1>
  <p class="lede">Архивная страница: официальные курсы на {russian_date(when)}
  ({WEEKDAYS[when.weekday()]}).</p>
  {ad_slot(cfg, 'top')}
  {rates_table(day, prev_day, "../")}
  <div class="pager">{''.join(pager)}</div>
  {affiliate_block(cfg)}
</div></main>
{site_footer(cfg, day, "../")}
</body>
</html>
"""


def build_currency(cfg: dict, day: str, code: str, days: list[str]) -> str:
    """Страница одной валюты: курс на сегодня, график и история по дням."""
    rates = HISTORY_CACHE["dates"][day]
    item = rates.get(code)
    if not item:
        raise RuntimeError(f"Нет курса {code} на {day}")
    when = date.fromisoformat(day)
    name = str(item.get("name") or code)
    nominal = int(item["n"])
    per = per_unit(item)
    title = f"{name} ({code}): курс к рублю на {russian_date(when)}"
    description = (
        f"Официальный курс ЦБ РФ на {russian_date(when)}: {rub(item['v'], 4)} руб. за "
        f"{nominal} {code} ({rub(per, 4)} руб. за 1). График, динамика и история курса."
    )
    canonical = f"{cfg['site']['base_url'].rstrip('/')}/currency/{code}.html"

    series = []
    for stamp in days:
        it = (HISTORY_CACHE["dates"].get(stamp) or {}).get(code)
        if it:
            series.append((stamp, it["v"], per_unit(it), int(it["n"])))
    chart = sparkline(days, code, f"{name} ({code})")

    rows = []
    for idx in range(len(series) - 1, max(-1, len(series) - 31), -1):
        stamp, val, unit, row_nominal = series[idx]
        prev_unit = series[idx - 1][2] if idx > 0 else None
        rows.append(
            "<tr>"
            f'<td><a href="../archive/{stamp}.html">{russian_short(date.fromisoformat(stamp))}</a></td>'
            f"<td>{row_nominal}</td>"
            f"<td>{rub(val)}</td>"
            f"<td>{rub(unit, 6)}</td>"
            f"<td>{delta_html(unit, prev_unit)}</td>"
            "</tr>"
        )

    chips = "".join(
        f'<li><a href="{escape(c)}.html">'
        f'{escape((rates.get(c) or {}).get("name") or c)} ({escape(c)})</a></li>'
        for c in sorted(rates) if c != code
    )

    return f"""{head_block(cfg, title, description, canonical, "../")}
<body>
{site_header(cfg, "../")}
<main><div class="wrap">
  <h1>{escape(name)} ({escape(code)}) — курс к рублю</h1>
  <p class="lede">Официальный курс ЦБ РФ на {russian_date(when)} ({WEEKDAYS[when.weekday()]}):
  <strong>{rub(item['v'], 4)} руб.</strong> за {nominal} {escape(code)} ·
  {rub(per, 4)} руб. за 1 {escape(code)}.</p>

  {ad_slot(cfg, 'top')}

  <h2>Сколько стоит {escape(name)}</h2>
  <div class="conv"><p class="legend">1 {escape(code)} = {rub(per, 4)} ₽ ·
  10 {escape(code)} = {rub(per * 10, 2)} ₽ ·
  100 {escape(code)} = {rub(per * 100, 2)} ₽ ·
  1000 {escape(code)} = {rub(per * 1000, 2)} ₽ — по официальному курсу ЦБ РФ на
  {russian_date(when)}.</p></div>

  {chart}

  {ad_slot(cfg, 'middle')}

  <h2>Курс {escape(name)} по дням</h2>
  <table>
    <thead><tr><th>Дата</th><th>Номинал</th><th>Курс за номинал, ₽</th>
    <th>Курс за 1, ₽</th><th>Изменение</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>

  {ad_slot(cfg, 'bottom')}

  {affiliate_block(cfg)}

  <h2>Курсы других валют</h2>
  <ul class="arch">{chips}</ul>
  <p><a href="../index.html">← Все курсы на сегодня</a></p>
</div></main>
{site_footer(cfg, day, "../")}
</body>
</html>
"""


def build_about(cfg: dict, day: str) -> str:
    when = date.fromisoformat(day)
    email = str(cfg.get("contacts", {}).get("email") or "").strip()
    contact = (f'<p>Связь с администрацией сайта: '
               f'<a href="mailto:{escape(email)}">{escape(email)}</a>.</p>') if email else ""
    metrica_on = str(cfg.get("metrica_id") or "").strip().isdigit()
    ads_on = bool(cfg.get("ads", {}).get("enabled"))
    aff_on = affiliate_enabled(cfg)
    analytics = ("Для анализа посещаемости используется Яндекс Метрика (обезличенные данные, cookie)."
                 if metrica_on else "Счётчики аналитики на сайте не установлены.")
    if ads_on and aff_on:
        advertising = "На сайте показываются рекламные материалы рекламной сети и партнёрские предложения."
    elif ads_on:
        advertising = "На сайте показываются рекламные материалы рекламной сети."
    elif aff_on:
        advertising = "На сайте размещены партнёрские предложения финансовых сервисов."
    else:
        advertising = "Рекламные материалы и партнёрские ссылки на сайте не размещаются."
    title = "О сайте — Курсы валют ЦБ РФ"
    description = ("Что публикует сайт, откуда берутся курсы валют, как часто обновляются "
                   "данные и как связаться с администрацией.")
    canonical = f"{cfg['site']['base_url'].rstrip('/')}/about.html"
    return f"""{head_block(cfg, title, description, canonical)}
<body>
{site_header(cfg)}
<main><div class="wrap">
  <h1>О сайте</h1>
  <div class="doc">
    <p>«{escape(cfg['site']['name'])}» — информационный сайт с официальными курсами
    иностранных валют к российскому рублю, которые устанавливает Центральный банк
    Российской Федерации.</p>
    <h2>Откуда берутся данные</h2>
    <p>Курсы загружаются автоматически из официального открытого источника ЦБ РФ
    (cbr.ru, XML-выгрузка «Курсы валют на заданную дату»). Значения не изменяются и
    не округляются относительно оригинала: помимо курса в таблице указан номинал
    валюты, а конвертер пересчитывает стоимость одной единицы.</p>
    <h2>Как часто обновляется информация</h2>
    <p>ЦБ РФ публикует новые курсы по рабочим дням. Сайт проверяет обновление
    несколько раз в день и автоматически пересобирает страницы, графики и архив.
    Если данные за какой-то день не загрузились, сайт догружает их при следующем
    обновлении. Актуальность последней загрузки указана в подвале каждой страницы
    (сегодня — {russian_date(when)}).</p>
    <h2>Архив и конвертер</h2>
    <p>Для каждой даты доступна отдельная архивная страница с полной таблицей курсов.
    На главной странице собраны карточки основных валют, график динамики и конвертер,
    который считает по официальному курсу выбранного дня.</p>
    <h2>Дисклеймер</h2>
    <p>Сайт носит справочно-информационный характер. Материалы не являются
    инвестиционной рекомендацией, офертой или призывом к совершению сделок.
    Курсы коммерческих банков и обменных пунктов могут отличаться от курсов ЦБ РФ.</p>
    <h2>Аналитика и реклама</h2>
    <p>{analytics} {advertising}</p>
    <h2>Контакты</h2>
    {contact or '<p>Контактный адрес размещён в разделе «Политика конфиденциальности».</p>'}
    <p>Порядок обработки данных описан в
    <a href="privacy.html">Политике конфиденциальности</a>.</p>
  </div>
</div></main>
{site_footer(cfg, day, "")}
</body>
</html>
"""


def build_privacy(cfg: dict, day: str) -> str:
    when = date.fromisoformat(day)
    email = str(cfg.get("contacts", {}).get("email") or "").strip()
    metrica_on = str(cfg.get("metrica_id") or "").strip().isdigit()
    ads_on = bool(cfg.get("ads", {}).get("enabled"))
    aff_on = affiliate_enabled(cfg)
    if ads_on and aff_on:
        ads_plain = ("На сайте размещаются рекламные материалы рекламной сети и партнёрские "
                     "ссылки на финансовые сервисы. Рекламодатели, рекламная сеть и партнёрские "
                     "программы могут использовать cookie и идентификаторы устройства, чтобы "
                     "показывать персонализированную рекламу, считать показы и заявки. Сайт не "
                     "передаёт им ваши имя, телефон или адрес электронной почты.")
    elif ads_on:
        ads_plain = ("На сайте размещаются рекламные материалы рекламной сети. Рекламодатель и "
                     "рекламная сеть могут использовать cookie и идентификаторы устройства, чтобы "
                     "показывать персонализированную рекламу и считать показы. Сайт не передаёт им "
                     "ваши имя, телефон или адрес электронной почты.")
    elif aff_on:
        ads_plain = ("На сайте размещены партнёрские ссылки на финансовые сервисы (карты, вклады, "
                     "обмен валюты и т.п.). Переход по такой ссылке ведёт на внешний сайт; "
                     "партнёрская платформа может использовать cookie, чтобы учесть переход и "
                     "начислить вознаграждение. Сайт не передаёт платформе ваши имя, телефон или "
                     "адрес электронной почты.")
    else:
        ads_plain = "Рекламные материалы и партнёрские ссылки на сайте не размещаются."
    title = "Политика конфиденциальности — Курсы валют ЦБ РФ"
    description = ("Как сайт обрабатывает данные посетителей: cookie, аналитика, "
                   "реклама, права пользователей и контакты администрации.")
    canonical = f"{cfg['site']['base_url'].rstrip('/')}/privacy.html"
    analytics_block = (
        """<h2>Аналитика</h2>
    <p>На сайте используется сервис Яндекс Метрика (ООО «ЯНДЕКС»). Счётчик собирает
    обезличенные технические сведения: адрес страницы, источник перехода, тип устройства
    и браузера, примерное местоположение, действия на странице. Эти данные обрабатываются
    в соответствии с условиями Яндекса и используются только для анализа посещаемости
    и улучшения сайта. Отключить сбор можно, запретив cookie и скрипты в настройках
    браузера.</p>"""
        if metrica_on else
        """<h2>Аналитика</h2>
    <p>Счётчики веб-аналитики на сайте не установлены, данные о посещениях
    в обезличенном виде могут сохраняться в стандартных журналах хостинг-провайдера
    (GitHub Pages).</p>"""
    )
    ads_block = f"""<h2>Реклама и партнёрские ссылки</h2>
    <p>{ads_plain}</p>"""
    contact = (f'<p>По вопросам обработки данных: '
               f'<a href="mailto:{escape(email)}">{escape(email)}</a>.</p>') if email else \
              '<p>Контактный адрес администрации будет указан здесь после настройки сайта.</p>'
    return f"""{head_block(cfg, title, description, canonical)}
<body>
{site_header(cfg)}
<main><div class="wrap">
  <h1>Политика конфиденциальности</h1>
  <p class="lede">Редакция от {russian_date(when)}</p>
  <div class="doc">
    <p>Настоящая политика описывает, какие сведения может получать сайт
    «{escape(cfg['site']['name'])}» при посещении его страниц, и как они используются.</p>
    <h2>Какие данные мы собираем</h2>
    <p>Сайт не требует регистрации и не запрашивает персональные данные: имя, телефон,
    адрес, паспортные данные. Вы можете пользоваться конвертером и таблицами без
    указания какой-либо информации о себе.</p>
    <h2>Cookie и технические данные</h2>
    <p>Сайт и подключённые сервисы могут сохранять в браузере файлы cookie и
    обрабатывать технические данные: IP-адрес, тип браузера и устройства, дату и время
    запроса. Эти сведения нужны для корректной работы страниц, защиты от перегрузок
    и статистики. Вы можете удалить или запретить cookie в настройках браузера.</p>
    {analytics_block}
    {ads_block}
    <h2>Передача данных третьим лицам</h2>
    <p>Администрация сайта не продаёт и не передаёт полученные сведения третьим лицам,
    за исключением случаев, когда это требуется по закону, а также технической
    обработки подключёнными сервисами (хостинг, аналитика, рекламная сеть, партнёрские
    программы), указанными выше.</p>
    <h2>Права пользователей и контакты</h2>
    <p>Вы вправе запросить информацию об обработке ваших данных, их уточнение или
    удаление, обратившись к администрации сайта.</p>
    {contact}
    <h2>Изменения политики</h2>
    <p>Актуальная редакция всегда доступна на этой странице. Дата последнего
    обновления — {russian_date(when)}.</p>
  </div>
</div></main>
{site_footer(cfg, day, "")}
</body>
</html>
"""


def build_sitemap(cfg: dict, days: list[str]) -> str:
    root = cfg["site"]["base_url"].rstrip("/")
    urls = [f"<url><loc>{escape(root)}/</loc><lastmod>{days[-1]}</lastmod>"
            f"<changefreq>daily</changefreq><priority>1.0</priority></url>"]
    for stamp in reversed(days):
        urls.append(
            f"<url><loc>{escape(root)}/archive/{stamp}.html</loc>"
            f"<lastmod>{stamp}</lastmod><changefreq>monthly</changefreq>"
            f"<priority>0.6</priority></url>"
        )
    for code in sorted(HISTORY_CACHE["dates"][days[-1]]):
        prio = "0.9" if code in CARD_CODES else "0.7"
        urls.append(
            f"<url><loc>{escape(root)}/currency/{code}.html</loc>"
            f"<lastmod>{days[-1]}</lastmod><changefreq>daily</changefreq>"
            f"<priority>{prio}</priority></url>"
        )
    for page in ("about.html", "privacy.html"):
        urls.append(
            f"<url><loc>{escape(root)}/{page}</loc>"
            f"<lastmod>{days[-1]}</lastmod><changefreq>yearly</changefreq>"
            f"<priority>0.3</priority></url>"
        )
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(urls) + "</urlset>\n")


def build_rss(cfg: dict, days: list[str]) -> str:
    root = cfg["site"]["base_url"].rstrip("/")
    items = []
    for stamp in reversed(days[-20:]):
        when = date.fromisoformat(stamp)
        usd = (HISTORY_CACHE["dates"][stamp].get("USD") or {}).get("v")
        post = ""
        if usd:
            post = f" Доллар — {rub(usd, 2)} ₽."
        items.append(
            "<item>"
            f"<title>Курс валют ЦБ РФ на {russian_date(when)}</title>"
            f"<link>{escape(root)}/archive/{stamp}.html</link>"
            f"<guid>{escape(root)}/archive/{stamp}.html</guid>"
            f"<pubDate>{when.strftime('%a, %d %b %Y')} 12:00:00 +0300</pubDate>"
            f"<description>Официальные курсы ЦБ РФ на {russian_date(when)}.{escape(post)}</description>"
            "</item>"
        )
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0"><channel>'
            f"<title>{escape(cfg['site']['name'])}</title>"
            f"<link>{escape(root)}/</link>"
            "<description>Официальные курсы валют ЦБ РФ, обновляются ежедневно</description>"
            "<language>ru</language>"
            + "".join(items) + "</channel></rss>\n")


# --------------------------------------------------------------------------- #
#  Сборка
# --------------------------------------------------------------------------- #

def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def render_site(cfg: dict) -> dict:
    days = sorted(HISTORY_CACHE["dates"])
    if not days:
        raise RuntimeError("История пуста — нечего собирать.")

    limit = max(int(cfg.get("archive_limit", 90)), 1)
    days = days[-limit:]
    today = days[-1]
    prev_map = {day: days[i - 1] if i > 0 else None for i, day in enumerate(days)}
    next_map = {day: days[i + 1] if i + 1 < len(days) else None for i, day in enumerate(days)}

    write(SITE / "assets" / "style.css", CSS.strip() + "\n")
    write(SITE / "assets" / "app.js", CONVERTER_JS.strip() + "\n")
    indexnow_key = str(cfg.get("indexnow_key") or "").strip()
    if indexnow_key:
        write(SITE / f"{indexnow_key}.txt", indexnow_key)
    for old_key in SITE.glob("*.txt"):
        if old_key.name.startswith("indexnow") or (len(old_key.stem) == 32 and old_key.read_text(encoding="utf-8", errors="ignore").strip() != indexnow_key):
            try:
                old_key.unlink()
            except OSError:
                pass
    # Файлы подтверждения владения сайтом (например, для рекламных сетей).
    for name, content in (cfg.get("verify_files") or {}).items():
        safe = Path(str(name)).name
        if not safe or safe in {".", ".."}:
            continue
        write(SITE / safe, str(content))
    # Пользовательский домен: GitHub Pages читает файл CNAME в корне.
    domain = str(cfg["site"].get("custom_domain") or "").strip().lower()
    cname_file = SITE / "CNAME"
    if domain:
        write(cname_file, domain + "\n")
    elif cname_file.exists():
        try:
            cname_file.unlink()
        except OSError:
            pass
    write(SITE / "index.html", build_index(cfg, today, prev_map[today], days))
    write(SITE / "about.html", build_about(cfg, today))
    write(SITE / "privacy.html", build_privacy(cfg, today))
    for day in days:
        write(SITE / "archive" / f"{day}.html",
              build_archive(cfg, day, prev_map[day], next_map[day]))
    # Страницы валют: один URL на валюту, обновляется каждый день.
    currency_dir = SITE / "currency"
    stale = {p.name for p in currency_dir.glob("*.html")} if currency_dir.exists() else set()
    for code in sorted(HISTORY_CACHE["dates"][today]):
        write(currency_dir / f"{code}.html", build_currency(cfg, today, code, days))
        stale.discard(f"{code}.html")
    for old in sorted(stale):
        try:
            (currency_dir / old).unlink()
        except OSError:
            pass
    write(SITE / "sitemap.xml", build_sitemap(cfg, days))
    write(SITE / "rss.xml", build_rss(cfg, days))
    root = cfg["site"]["base_url"].rstrip("/")
    write(SITE / "robots.txt",
          f"User-agent: *\nAllow: /\nSitemap: {root}/sitemap.xml\n")
    write(SITE / ".nojekyll", "")

    return {"today": today, "days": len(days), "currencies": len(HISTORY_CACHE["dates"][today])}


def main(argv: list[str]) -> int:
    global HISTORY_CACHE
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - старые консоли могут не поддерживать
            pass
    cfg = load_config()
    hist = load_history()
    HISTORY_CACHE = hist

    offline = "--offline" in argv
    backfill = int(cfg.get("backfill_days", 90))
    if "--backfill" in argv:
        idx = argv.index("--backfill")
        try:
            backfill = int(argv[idx + 1])
        except (IndexError, ValueError):
            print("[!] После --backfill нужно число дней. Использую значение из config.json.")

    try:
        if not offline:
            update_history(hist, backfill)
            save_history(hist)
    except Exception as exc:  # noqa: BLE001
        print(f"[!] Обновление курсов не удалось: {exc}")
        if not hist["dates"]:
            print("[x] История пуста, собирать нечего. Выход.")
            return 1
        print("[i] Собираю сайт из уже сохранённой истории.")
    HISTORY_CACHE = hist

    stats = render_site(cfg)
    usd = (hist["dates"].get(stats["today"]) or {}).get("USD")
    eur = (hist["dates"].get(stats["today"]) or {}).get("EUR")
    print(f"[ok] Сайт собран: {stats['days']} дней в архиве, "
          f"{stats['currencies']} валют на {stats['today']}")
    if usd:
        tail = f", EUR = {rub(eur['v'], 2)} руб." if eur else ""
        print(f"     USD = {rub(usd['v'], 2)} руб." + tail)
    print(f"     Открыть: {SITE / 'index.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
