#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
주가 이벤트 텔레그램 알리미
──────────────────────────
감시하는 것
  1) 가격   : 보유 종목·지수·선물·VIX·비트코인·환율의 급등락 / 몇 분 사이 순간 급변
  2) 뉴스   : 종목별 구글뉴스 + 시장 전체 속보(MarketWatch, 연준 발표 등) 키워드 점수화
  3) 공시   : SEC 8-K(실적·계약·임원·상장폐지 등), 증자(424B/S-3), 13D(대주주)
  4) 일정   : FOMC 등 발표 N분 전 미리 알림
  (선택) AI : 걸러진 뉴스만 AI가 중요도 판정 + 한국어 한 줄 요약

실행
  python bot.py            상시 실행 (권장)
  python bot.py --check    텔레그램·데이터 소스 연결 점검
  python bot.py --test     텔레그램으로 샘플 알림 보내기
  python bot.py --once     한 번만 돌고 종료 (GitHub Actions 용)
  python bot.py --dry-run  텔레그램 대신 콘솔에 출력
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
BASE = Path(__file__).resolve().parent
log = logging.getLogger("alert")

SEV_EMOJI = {"critical": "🔴", "high": "🟠", "info": "🟡"}
SESSION_KO = {"pre": "프리장", "regular": "정규장", "after": "애프터장"}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"


# ════════════════════════════════════════════════════════════════
#  공통 유틸
# ════════════════════════════════════════════════════════════════
def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def esc(s) -> str:
    return html.escape(str(s), quote=False)


def now_kst() -> datetime:
    return datetime.now(KST)


def kst_str(dt: datetime | None = None) -> str:
    return (dt or now_kst()).astimezone(KST).strftime("%m/%d %H:%M")


def sha(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "ignore")).hexdigest()[:16]


def fmt_price(p: float) -> str:
    if p >= 1000:
        return f"{p:,.0f}"
    if p >= 10:
        return f"{p:,.2f}"
    return f"{p:,.3f}"


def kday(dt: datetime) -> str:
    dt = dt.astimezone(KST)
    return f"{dt:%m/%d}({'월화수목금토일'[dt.weekday()]}) {dt:%H:%M}"


def ago(dt: datetime | None) -> str:
    if not dt:
        return ""
    m = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
    if m < 1:
        return "방금"
    if m < 60:
        return f"{m}분 전"
    return f"{m // 60}시간 {m % 60}분 전"


def kw_regex(word: str) -> re.Pattern:
    """영어는 단어 경계, 한국어는 포함 여부로 매칭."""
    if re.search(r"[가-힣]", word):
        return re.compile(re.escape(word))
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(word) + r"(?![A-Za-z0-9])", re.I)


def norm_title(t: str) -> str:
    t = re.sub(r"\s+[-|–]\s+[^-|–]{2,40}$", "", t)  # " - Reuters" 같은 출처 꼬리 제거
    t = t.lower()
    t = re.sub(r"[^0-9a-z가-힣%.+ ]", " ", t)
    return " ".join(t.split())


def similar(a: str, b: str, th: float = 0.55) -> bool:
    A, B = set(a.split()), set(b.split())
    if len(A) < 3 or len(B) < 3:
        return a == b
    return len(A & B) / len(A | B) >= th


def in_window(window: str, t: datetime) -> bool:
    """'02:00-08:00' 같은 KST 시간대 안인지."""
    if not window:
        return False
    try:
        a, b = window.split("-")
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
    except ValueError:
        return False
    x = t.hour * 60 + t.minute
    s, e = ah * 60 + am, bh * 60 + bm
    return s <= x < e if s <= e else (x >= s or x < e)


def entry_time(e) -> datetime | None:
    for k in ("published_parsed", "updated_parsed"):
        v = e.get(k)
        if v:
            return datetime(*v[:6], tzinfo=timezone.utc)
    return None


def fetch_feed(url: str, headers: dict | None = None, timeout: int = 15):
    r = requests.get(url, headers=headers or {"User-Agent": UA}, timeout=timeout)
    r.raise_for_status()
    parsed = feedparser.parse(r.content)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"피드 파싱 실패: {parsed.bozo_exception}")
    return parsed


def google_news_url(query: str, lang: str = "en") -> str:
    loc = {"hl": "ko", "gl": "KR", "ceid": "KR:ko"} if lang == "ko" else {"hl": "en-US", "gl": "US", "ceid": "US:en"}
    return "https://news.google.com/rss/search?" + urlencode({"q": query, **loc})


# ════════════════════════════════════════════════════════════════
#  상태 저장 (SQLite)
# ════════════════════════════════════════════════════════════════
class State:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, ts REAL);
            CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS sent(ts REAL, kind TEXT, sev TEXT, title TEXT);
            """
        )
        self.db.commit()

    def seen(self, uid: str) -> bool:
        return self.db.execute("SELECT 1 FROM seen WHERE id=?", (uid,)).fetchone() is not None

    def mark(self, uid: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (uid, time.time()))

    def get(self, k: str, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, k: str, v) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v, ensure_ascii=False)))
        self.db.commit()

    def log_sent(self, kind: str, sev: str, title: str) -> None:
        self.db.execute("INSERT INTO sent VALUES(?,?,?,?)", (time.time(), kind, sev, title))
        self.db.commit()

    def count_sent(self, since: float, kind: str | None = None) -> int:
        q, args = "SELECT COUNT(*) FROM sent WHERE ts>=?", [since]
        if kind:
            q += " AND kind=?"
            args.append(kind)
        return self.db.execute(q, args).fetchone()[0]

    def recent_titles(self, since: float) -> list[str]:
        rows = self.db.execute("SELECT title FROM sent WHERE kind='news' AND ts>=?", (since,)).fetchall()
        return [r[0] for r in rows]

    def commit(self) -> None:
        self.db.commit()

    def prune(self) -> None:
        cut = time.time() - 14 * 86400
        self.db.execute("DELETE FROM seen WHERE ts<?", (cut,))
        self.db.execute("DELETE FROM sent WHERE ts<?", (cut,))
        old = (now_kst() - timedelta(days=4)).strftime("%Y-%m-%d")
        for (k,) in self.db.execute("SELECT k FROM kv WHERE k LIKE 'price:%'").fetchall():
            parts = k.split(":")
            if len(parts) > 2 and parts[2] < old:
                self.db.execute("DELETE FROM kv WHERE k=?", (k,))
        self.db.execute("DELETE FROM kv WHERE k LIKE 'hb:%' AND k < ?", (f"hb:{old}",))
        self.db.commit()


# ════════════════════════════════════════════════════════════════
#  텔레그램
# ════════════════════════════════════════════════════════════════
class Telegram:
    def __init__(self, token: str, chat_id: str, dry_run: bool = False):
        self.token, self.chat_id, self.dry = token, str(chat_id), dry_run

    def call(self, method: str, http_timeout: int = 20, **params):
        r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}", json=params, timeout=http_timeout)
        return r.status_code, r.json()

    def send(self, text: str, silent: bool = False) -> bool:
        if self.dry:
            print("\n" + ("🔕 " if silent else "") + re.sub(r"<[^>]+>", "", text) + "\n" + "─" * 40)
            return True
        params = dict(chat_id=self.chat_id, text=text[:4000], parse_mode="HTML",
                      disable_web_page_preview=True, disable_notification=silent)
        for _ in range(3):
            try:
                code, data = self.call("sendMessage", **params)
            except requests.RequestException as e:
                log.warning("텔레그램 전송 오류: %s", e)
                time.sleep(3)
                continue
            if data.get("ok"):
                return True
            if code == 429:
                time.sleep(data.get("parameters", {}).get("retry_after", 5) + 1)
                continue
            if "parse" in str(data.get("description", "")).lower():  # HTML 깨지면 평문으로 재시도
                params.pop("parse_mode", None)
                params["text"] = re.sub(r"<[^>]+>", "", text)[:4000]
                continue
            log.warning("텔레그램 전송 실패: %s", data)
            return False
        return False

    def updates(self, offset: int) -> list:
        if self.dry:
            return []
        try:
            _, data = self.call("getUpdates", http_timeout=10, offset=offset, timeout=0)
        except requests.RequestException:
            return []
        return data.get("result", []) if data.get("ok") else []


# ════════════════════════════════════════════════════════════════
#  알림 발송 (무음 시간·음소거·중복·시간당 상한 처리)
# ════════════════════════════════════════════════════════════════
class Notifier:
    def __init__(self, cfg: dict, tg: Telegram, state: State):
        self.g = cfg.get("general", {})
        self.tg, self.state = tg, state

    def notify(self, kind: str, sev: str, title: str, body: str, dedup: str | None = None) -> bool:
        now = time.time()
        if now < self.state.get("muted_until", 0) and sev != "critical":
            log.info("[음소거] %s", title)
            return False
        if dedup:
            n = norm_title(dedup)
            if any(similar(n, t) for t in self.state.recent_titles(now - 12 * 3600)):
                log.info("[중복] %s", dedup)
                return False
        if kind == "news" and sev != "critical":
            if self.state.count_sent(now - 3600, "news") >= int(self.g.get("news_per_hour_cap", 15)):
                log.info("[시간당 상한] %s", title)
                return False
        silent = sev == "info" or (sev != "critical" and in_window(self.g.get("quiet_hours", ""), now_kst()))
        text = f"{SEV_EMOJI.get(sev, '')} <b>{esc(title)}</b>\n{body}"
        ok = self.tg.send(text, silent=silent)
        if ok:
            self.state.log_sent(kind, sev, norm_title(dedup) if dedup else title)
            log.info("[전송 %s] %s", sev, title)
        return ok

    def system(self, text: str, silent: bool = True) -> None:
        self.tg.send(text, silent=silent)


class Health:
    """소스가 연속으로 실패하면 한 번 경고, 복구되면 알려줌."""

    def __init__(self, notifier: Notifier, limit: int = 5):
        self.n, self.limit, self.fails, self.warned = notifier, limit, {}, set()

    def ok(self, name: str) -> None:
        self.fails[name] = 0
        if name in self.warned:
            self.warned.discard(name)
            self.n.system(f"✅ <b>{esc(name)}</b> 다시 정상 수신 중")

    def fail(self, name: str, err) -> None:
        self.fails[name] = self.fails.get(name, 0) + 1
        log.warning("[%s] 실패 %d회: %s", name, self.fails[name], err)
        if self.fails[name] == self.limit and name not in self.warned:
            self.warned.add(name)
            self.n.system(f"⚠️ <b>{esc(name)}</b> {self.limit}회 연속 실패\n<code>{esc(str(err)[:300])}</code>")


# ════════════════════════════════════════════════════════════════
#  1) 가격 감시
# ════════════════════════════════════════════════════════════════
def close_series(df, sym: str):
    """yfinance 결과에서 종목 하나의 종가 시리즈를 꺼냄(버전별 컬럼 구조 차이 흡수)."""
    import pandas as pd

    if df is None or getattr(df, "empty", True):
        return None
    try:
        if isinstance(df.columns, pd.MultiIndex):
            if sym in df.columns.get_level_values(0):
                s = df[sym]["Close"]
            elif sym in df.columns.get_level_values(1):
                s = df["Close"][sym]
            else:
                return None
        else:
            s = df["Close"]
        s = s.dropna()
        return s if len(s) else None
    except KeyError:
        return None


class PriceMonitor:
    name = "가격(야후 파이낸스)"

    def __init__(self, cfg: dict, state: State, notifier: Notifier):
        self.p = cfg.get("price", {})
        self.state, self.n = state, notifier
        self._daily, self._daily_ts = None, 0.0

    # ── 데이터 ──
    def _download(self, syms: list[str], **kw):
        import yfinance as yf

        return yf.download(syms, group_by="ticker", progress=False, threads=True,
                           auto_adjust=False, multi_level_index=True, **kw)

    def _daily_bars(self, syms: list[str]):
        if self._daily is None or time.time() - self._daily_ts > 600 or \
                any(close_series(self._daily, s) is None for s in syms):
            self._daily = self._download(syms, period="10d", interval="1d")
            self._daily_ts = time.time()
        return self._daily

    def snapshot(self, sym: str, intraday, daily, extended: bool = True) -> dict | None:
        import pandas as pd

        s = close_series(intraday, sym)
        d = close_series(daily, sym)
        if s is None or d is None:
            return None
        last_ts = s.index[-1]
        if last_ts.tzinfo is None:
            last_ts = last_ts.tz_localize("UTC")
        last = float(s.iloc[-1])
        ts_utc = last_ts.to_pydatetime().astimezone(timezone.utc)
        age = (datetime.now(timezone.utc) - ts_utc).total_seconds() / 60
        sess_date = last_ts.date()

        session, suffix = "regular", "D"
        if extended:
            et = ts_utc.astimezone(ET)
            hm = et.hour * 60 + et.minute
            session = "pre" if hm < 570 else ("regular" if hm < 960 else "after")
            sess_date = et.date()

        ddates = [i.date() for i in d.index]
        ref = None
        if session == "after":  # 애프터장은 당일 종가 대비
            same = [float(v) for dt, v in zip(ddates, d.values) if dt == sess_date]
            if same:
                ref, suffix = same[-1], "AH"
        if ref is None:
            prev = [float(v) for dt, v in zip(ddates, d.values) if dt < sess_date]
            if not prev:
                return None
            ref = prev[-1]
        if not ref:
            return None

        sudden = None
        win = int(self.p.get("sudden_window_min", 5))
        prior = s[s.index <= s.index[-1] - pd.Timedelta(minutes=win)]
        if len(prior) and (s.index[-1] - prior.index[-1]) <= pd.Timedelta(minutes=win * 3):
            p0 = float(prior.iloc[-1])
            if p0:
                sudden = (last / p0 - 1) * 100

        return dict(sym=sym, last=last, ref=ref, chg=(last / ref - 1) * 100, session=session,
                    date=str(sess_date), suffix=suffix, age=age, sudden=sudden)

    # ── 실행 ──
    def run(self, entries: list[dict]) -> None:
        bases = [e["symbol"] for e in entries]
        linked = [l for e in entries for l in e.get("linked", [])]
        syms = sorted(set(bases + linked))
        intraday = self._download(syms, period="5d", interval="1m", prepost=True)
        daily = self._daily_bars(syms)
        ext = {e["symbol"]: e.get("extended", True) for e in entries}
        snaps = {s: self.snapshot(s, intraday, daily, ext.get(s, True)) for s in syms}
        if all(v is None for v in snaps.values()):
            raise RuntimeError("가격 데이터를 하나도 받지 못함")
        for e in entries:
            snap = snaps.get(e["symbol"])
            if snap and snap["age"] <= float(self.p.get("stale_min", 15)):
                self._check(e, snap, snaps)
        self.state.commit()

    def _linked_line(self, e: dict, snaps: dict) -> str:
        parts = []
        for l in e.get("linked", []):
            sn = snaps.get(l)
            if sn and sn["age"] <= 60:
                parts.append(f"{esc(l)} <b>{sn['chg']:+.1f}%</b> ({fmt_price(sn['last'])})")
        return ("🔗 연관 보유: " + ", ".join(parts) + "\n") if parts else ""

    def _check(self, e: dict, sn: dict, snaps: dict) -> None:
        sym, name = e["symbol"], e.get("name", e["symbol"])
        label = f"{name} ({sym})" if name != sym else sym
        chart = f'<a href="https://finance.yahoo.com/quote/{quote(sym)}">차트</a>'
        foot = f"🕐 {kst_str()} KST · {chart}"

        # (a) 하루 등락률 단계
        levels = e.get("levels") or self.p.get("levels", [4, 7, 10, 15, 20])
        chg = sn["chg"]
        hit = [i for i, lv in enumerate(levels) if abs(chg) >= lv]
        if hit:
            top = max(hit)
            key = f"price:{sym}:{sn['date']}:{sn['suffix']}:{'up' if chg > 0 else 'down'}"
            if top > self.state.get(key, -1):
                sev = "info" if top == 0 else ("high" if top == 1 else "critical")
                word = "급등" if chg > 0 else "급락"
                title = f"[가격] {label} {word} {chg:+.1f}%"
                ref_label = "당일 종가" if sn["suffix"] == "AH" else "전일 종가"
                body = (f"{'📈' if chg > 0 else '📉'} {SESSION_KO[sn['session']]} · 현재 <b>{fmt_price(sn['last'])}</b>"
                        f" ({ref_label} {fmt_price(sn['ref'])})\n" + self._linked_line(e, snaps) + foot)
                if self.n.notify("price", sev, title, body):
                    self.state.set(key, top)

        # (b) 절대 수준 돌파 (VIX 25/30/40 등)
        above = e.get("above", [])
        crossed = [i for i, lv in enumerate(above) if sn["last"] >= lv]
        if crossed:  # 여러 단계를 한 번에 넘으면 가장 높은 단계만 알림
            top = max(crossed)
            key = f"price:{sym}:{sn['date']}:above"
            if top > self.state.get(key, -1):
                sev = "high" if top == 0 else "critical"
                title = f"[가격] {label} {above[top]} 돌파 ({fmt_price(sn['last'])})"
                body = f"⚠️ 시장 공포 확대 신호 · 전일 대비 {chg:+.1f}%\n{foot}"
                if self.n.notify("price", sev, title, body):
                    self.state.set(key, top)

        # (c) 몇 분 사이 순간 급변
        thr = float(e.get("sudden_pct", self.p.get("sudden_pct", 2.5)))
        if sn["sudden"] is not None and abs(sn["sudden"]) >= thr:
            d = "up" if sn["sudden"] > 0 else "down"
            key = f"sudden:{sym}:{d}"
            cool = float(self.p.get("sudden_cooldown_min", 30)) * 60
            if time.time() - self.state.get(key, 0) >= cool:
                win = self.p.get("sudden_window_min", 5)
                sev = "critical" if abs(sn["sudden"]) >= thr * 2 else "high"
                title = f"[순간급변] {label} {win}분 새 {sn['sudden']:+.1f}%"
                body = (f"⚡ {SESSION_KO[sn['session']]} · 현재 <b>{fmt_price(sn['last'])}</b> · 하루 {chg:+.1f}%\n"
                        + self._linked_line(e, snaps) + "뉴스가 곧 따라올 수 있어요.\n" + foot)
                if self.n.notify("price", sev, title, body):
                    self.state.set(key, time.time())

    def quick(self, sym: str) -> str:
        intraday = self._download([sym], period="5d", interval="1m", prepost=True)
        daily = self._download([sym], period="10d", interval="1d")
        sn = self.snapshot(sym, intraday, daily, extended=not sym.startswith("^") and "=" not in sym and "-" not in sym)
        if not sn:
            return f"{esc(sym)}: 데이터를 찾지 못했어요."
        return (f"<b>{esc(sym)}</b> {fmt_price(sn['last'])} ({sn['chg']:+.2f}%)\n"
                f"{SESSION_KO[sn['session']]} · 마지막 체결 {sn['age']:.0f}분 전")


# ════════════════════════════════════════════════════════════════
#  2) 뉴스 감시
# ════════════════════════════════════════════════════════════════
class Scorer:
    W = {"critical": 10, "high": 5}

    def __init__(self, kw: dict):
        self.rules = [(cat, self.W[cat], word, kw_regex(word))
                      for cat in ("critical", "high") for word in kw.get(cat, [])]
        self.market = [kw_regex(w) for w in kw.get("market_terms", [])]
        self.ignore = [re.compile(p, re.I) for p in kw.get("ignore", [])]

    def score(self, title: str) -> tuple[int, bool, list[str]]:
        """(점수, critical 여부, 걸린 키워드)"""
        if any(p.search(title) for p in self.ignore):
            return -100, False, []
        hits = [(cat, w, word) for cat, w, word, r in self.rules if r.search(title)]
        if not hits:
            return 0, False, []
        best = max(w for _, w, _ in hits)
        crit = any(cat == "critical" for cat, _, _ in hits)
        words = list(dict.fromkeys(word for _, _, word in hits))
        return best + min(len(hits) - 1, 3), crit, words

    def market_hit(self, title: str) -> bool:
        return any(r.search(title) for r in self.market)


class NewsMonitor:
    name = "뉴스"

    def __init__(self, cfg: dict, state: State, notifier: Notifier, health: Health, llm: "LLMJudge"):
        self.c = cfg.get("news", {})
        self.scorer = Scorer(cfg.get("keywords", {}))
        self.state, self.n, self.health, self.llm = state, notifier, health, llm

    def feeds(self, stocks: list[dict]) -> list[dict]:
        out = []
        for s in stocks:
            q = s.get("news_query", f'"{s["symbol"]}" stock')
            if q:
                out.append(dict(key=f"stock:{s['symbol']}", name=f"뉴스:{s['symbol']}",
                                url=google_news_url(f"{q} when:1d"), stock=s, base=0,
                                min=int(self.c.get("stock_min_score", 5))))
        for f in self.c.get("feeds", []):
            url = f.get("url") or google_news_url(f["google"], f.get("lang", "en"))
            out.append(dict(key=f"feed:{sha(url)}", name=f["name"], url=url, stock=None,
                            base=int(f.get("base", 0)), min=int(f.get("min", 10))))
        return out

    def run(self, stocks: list[dict]) -> None:
        aliases = [(s, [kw_regex(a) for a in [s["symbol"].lstrip("^")] + s.get("aliases", [])]) for s in stocks]
        max_age = timedelta(minutes=int(self.c.get("max_age_min", 120)))
        cands, batch_titles = [], []
        for f in self.feeds(stocks):
            try:
                parsed = fetch_feed(f["url"])
                self.health.ok(f["name"])
            except Exception as e:  # noqa: BLE001
                self.health.fail(f["name"], e)
                continue
            warm = self.state.get(f"warm:{f['key']}", False)
            for e in parsed.entries[:40]:
                title = html.unescape(e.get("title", "")).strip()
                if not title:
                    continue
                uid = "news:" + sha(e.get("id") or e.get("link") or title)
                if self.state.seen(uid):
                    continue
                self.state.mark(uid)
                if not warm:  # 처음 보는 피드는 기존 기사를 '읽음' 처리만
                    continue
                pub = entry_time(e)
                if pub and datetime.now(timezone.utc) - pub > max_age:
                    continue
                score, crit, words = self.scorer.score(title)
                if score < 0:
                    continue
                related = f["stock"]
                if related is None:  # 시장 전체 뉴스: 내 종목/시장 단어가 같이 있어야 점수 인정
                    for s, regs in aliases:
                        if any(r.search(title) for r in regs):
                            related = s
                            break
                    if related:
                        score += 3
                    elif not self.scorer.market_hit(title):
                        score -= 6
                score += f["base"]
                nt = norm_title(title)
                if any(similar(nt, t) for t in batch_titles):
                    continue
                batch_titles.append(nt)
                src = e.get("source", {}).get("title") if isinstance(e.get("source"), dict) else None
                cands.append(dict(title=title, link=e.get("link", ""), pub=pub, score=score, crit=crit,
                                  words=words, min=f["min"], feed=f["name"], src=src or f["name"],
                                  stock=related, from_stock_feed=f["stock"] is not None))
            if not warm:
                self.state.set(f"warm:{f['key']}", True)
                log.info("[%s] 첫 수신 — 기존 기사 %d개는 건너뜀", f["name"], len(parsed.entries))
        self.state.commit()
        self._dispatch(cands)

    def _dispatch(self, cands: list[dict]) -> None:
        judged = {}
        if self.llm.enabled:
            pool = [c for c in cands if c["score"] >= self.llm.prefilter]
            judged = self.llm.judge(pool)
        for c in cands:
            j = judged.get(id(c)) if self.llm.enabled else None
            if j is not None:
                if j["impact"] < self.llm.min_impact:
                    continue
                sev = "critical" if j["impact"] >= 9 else "high"
            else:
                if c["score"] < c["min"]:
                    continue
                sev = "critical" if c["crit"] and (c["from_stock_feed"] or c["stock"] or c["score"] >= 13) else "high"
            self._send(c, sev, j)

    def _send(self, c: dict, sev: str, j: dict | None) -> None:
        s = c["stock"]
        tag = f"{s.get('name', s['symbol'])} ({s['symbol']})" if s else "시장"
        title = f"[뉴스] {tag}"
        lines = [f"<b>{esc(c['title'])}</b>"]
        if j and j.get("summary"):
            arrow = {"+": "📈 ", "-": "📉 "}.get(j.get("dir"), "")
            lines.append(f"💬 {arrow}{esc(j['summary'])} <i>(AI {j['impact']}/10)</i>")
        elif c["words"]:
            lines.append("🏷 " + esc(", ".join(c["words"][:4])))
        meta = f"📰 {esc(c['src'])}"
        if c["pub"]:
            meta += f" · {ago(c['pub'])}"
        lines.append(meta)
        if c["link"]:
            lines.append(f'<a href="{html.escape(c["link"], quote=True)}">기사 열기</a>')
        self.n.notify("news", sev, title, "\n".join(lines), dedup=c["title"])


# ════════════════════════════════════════════════════════════════
#  (선택) AI 판정
# ════════════════════════════════════════════════════════════════
class LLMJudge:
    PROMPT = (
        "너는 미국 주식 단기 트레이더를 위한 속보 필터야. 각 헤드라인이 '지금 당장' 주가에 미칠 충격을 1~10으로 매겨.\n"
        "10=시장 전체가 흔들릴 사건(긴급 금리 결정, 서킷브레이커, 전쟁) 또는 보유 종목의 결정적 사건(인수, 파산, 실적 쇼크)\n"
        "7~8=보유 종목·반도체 섹터에 의미 있는 재료(가이던스, 대형 계약, 증자, 등급 변경, 관세·수출통제)\n"
        "1~4=분석 칼럼, 재탕 기사, 사소한 소식.\n"
        "보유/관심 종목: {holdings}\n"
        "반드시 JSON만 출력: {{\"results\":[{{\"id\":0,\"impact\":7,\"dir\":\"+|-|0\",\"summary\":\"한국어 한 줄 요약(40자 이내)\"}}]}}"
    )

    def __init__(self, cfg: dict, holdings: str):
        c = cfg.get("llm", {})
        self.provider = c.get("provider", "openai")
        self.model = c.get("model", "gpt-5-mini")
        self.min_impact = int(c.get("min_impact", 7))
        self.prefilter = int(c.get("prefilter", 2))
        self.key = os.environ.get("ANTHROPIC_API_KEY" if self.provider == "anthropic" else "OPENAI_API_KEY", "")
        self.enabled = bool(c.get("enabled")) and bool(self.key)
        self.holdings = holdings
        if c.get("enabled") and not self.key:
            log.warning("llm.enabled=true 인데 API 키가 없어 키워드 방식으로 동작합니다.")

    def judge(self, items: list[dict]) -> dict:
        """반환: {id(후보): {...}} — 판정 실패한 항목은 빠짐(키워드 기준으로 대체)."""
        out = {}
        if not items:
            return out
        for start in range(0, len(items), 15):
            chunk = items[start:start + 15]
            payload = "\n".join(f"{i}. [{c['stock']['symbol'] if c['stock'] else '시장'}] {c['title']}"
                                for i, c in enumerate(chunk))
            try:
                res = self._ask(self.PROMPT.format(holdings=self.holdings), payload)
                for r in res.get("results", []):
                    k = int(r["id"])
                    if 0 <= k < len(chunk):
                        out[id(chunk[k])] = dict(impact=int(r.get("impact", 0)), dir=r.get("dir", "0"),
                                                 summary=str(r.get("summary", ""))[:80])
            except Exception as e:  # noqa: BLE001
                log.warning("AI 판정 실패 → 키워드 기준 사용: %s", e)
        return out

    def _ask(self, system: str, user: str) -> dict:
        if self.provider == "anthropic":
            r = requests.post("https://api.anthropic.com/v1/messages", timeout=40, headers={
                "x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": self.model, "max_tokens": 1500, "system": system,
                      "messages": [{"role": "user", "content": user}]})
            r.raise_for_status()
            text = "".join(b.get("text", "") for b in r.json().get("content", []))
        else:
            r = requests.post("https://api.openai.com/v1/chat/completions", timeout=40,
                              headers={"Authorization": f"Bearer {self.key}"},
                              json={"model": self.model, "response_format": {"type": "json_object"},
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": user}]})
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", text, re.S)
        return json.loads(m.group(0) if m else text)


# ════════════════════════════════════════════════════════════════
#  3) SEC 공시 감시
# ════════════════════════════════════════════════════════════════
ITEMS_8K = {
    "1.01": ("중요 계약 체결", "high"), "1.02": ("중요 계약 해지", "high"), "1.03": ("파산·회생 절차", "critical"),
    "1.05": ("사이버보안 사고", "high"), "2.01": ("인수·매각 완료", "high"), "2.02": ("실적 발표", "high"),
    "2.03": ("대규모 채무 발생", "high"), "2.04": ("채무 조기상환 사유 발생", "critical"),
    "2.05": ("구조조정·감원 비용", "high"), "2.06": ("자산 손상차손", "high"),
    "3.01": ("상장폐지·상장요건 미달 통지", "critical"), "3.02": ("비등록 주식 발행(희석)", "high"),
    "3.03": ("주주 권리 변경", "high"), "4.01": ("감사인 변경", "high"),
    "4.02": ("과거 재무제표 신뢰 불가", "critical"), "5.01": ("경영권 변동", "critical"),
    "5.02": ("임원·이사 변동", "high"), "5.03": ("정관 변경", "info"), "5.07": ("주총 결과", "info"),
    "7.01": ("공정공시(Reg FD)", "info"), "8.01": ("기타 중요 사항", "high"), "9.01": ("재무제표·첨부", "info"),
}
FORMS = {
    "6-K": ("외국기업 수시공시", "high"), "S-3": ("증권 발행 등록(증자 가능성)", "high"),
    "S-3ASR": ("증권 발행 자동등록(증자 가능성)", "high"), "F-3": ("증권 발행 등록(증자 가능성)", "high"),
    "S-1": ("증권 발행 등록", "high"), "SC 13D": ("5% 이상 대주주·경영참여", "high"),
    "SC 13D/A": ("대주주 지분 변동", "high"), "SCHEDULE 13D": ("5% 이상 대주주·경영참여", "high"),
    "SCHEDULE 13D/A": ("대주주 지분 변동", "high"), "10-Q": ("분기 보고서", "info"),
    "10-K": ("연간 보고서", "info"), "20-F": ("연간 보고서", "info"), "40-F": ("연간 보고서", "info"),
}
SEV_RANK = {"info": 0, "high": 1, "critical": 2}


def classify_filing(form: str, summary: str) -> tuple[str | None, str]:
    form = form.strip().upper()
    if form.startswith("8-K"):
        items = re.findall(r"Item\s+(\d\.\d\d)", summary)
        if not items:
            return "high", "수시공시(8-K)"
        sev, descs = "info", []
        for it in dict.fromkeys(items):
            d, s = ITEMS_8K.get(it, (f"Item {it}", "info"))
            descs.append(f"{it} {d}")
            if SEV_RANK[s] > SEV_RANK[sev]:
                sev = s
        return sev, " / ".join(descs)
    if form.startswith("424B"):
        return "high", "증권 발행 설명서(공모·증자 실행 가능성)"
    if form in FORMS:
        d, s = FORMS[form]
        return s, d
    return None, ""


class SecMonitor:
    name = "SEC 공시"
    URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={t}&type=&dateb=&owner=exclude&count=15&output=atom"

    def __init__(self, cfg: dict, state: State, notifier: Notifier, health: Health):
        self.state, self.n, self.health = state, notifier, health
        self.ua = os.environ.get("SEC_USER_AGENT") or "stock-alert-bot admin@example.com"

    def run(self, stocks: list[dict]) -> None:
        for s in stocks:
            sym = s["symbol"]
            if not s.get("sec", True) or re.search(r"[\^=\-]", sym):
                continue
            src = f"SEC:{sym}"
            try:
                parsed = fetch_feed(self.URL.format(t=quote(sym)),
                                    headers={"User-Agent": self.ua, "Accept-Encoding": "gzip, deflate"})
                self.health.ok(src)
            except Exception as e:  # noqa: BLE001
                self.health.fail(src, e)
                continue
            warm = self.state.get(f"warm:sec:{sym}", False)
            for e in parsed.entries:
                uid = "sec:" + sha(e.get("id") or e.get("link", ""))
                if self.state.seen(uid):
                    continue
                self.state.mark(uid)
                if not warm:
                    continue
                form = (e.get("tags") or [{}])[0].get("term") or e.get("title", "").split(" - ")[0]
                summary = re.sub(r"<[^>]+>", " ", html.unescape(e.get("summary", "")))
                sev, desc = classify_filing(form, summary)
                if not sev:
                    continue
                title = f"[공시] {s.get('name', sym)} ({sym}) {form.strip()}"
                body = (f"📄 {esc(desc)}\n🕐 {ago(entry_time(e))} 접수 · "
                        f'<a href="{html.escape(e.get("link", ""), quote=True)}">원문</a>')
                self.n.notify("sec", sev, title, body)
            if not warm:
                self.state.set(f"warm:sec:{sym}", True)
            time.sleep(0.3)  # SEC 초당 요청 제한 배려
        self.state.commit()


# ════════════════════════════════════════════════════════════════
#  4) 일정 알림
# ════════════════════════════════════════════════════════════════
class CalendarMonitor:
    name = "일정"

    def __init__(self, cfg: dict, state: State, notifier: Notifier):
        self.c = cfg.get("events", {}) or {}
        self.state, self.n = state, notifier

    def upcoming(self, days: int = 14) -> list[tuple[datetime, str]]:
        now = datetime.now(timezone.utc)
        out = []
        for ev in self.c.get("list", []) or []:
            at = datetime.strptime(ev["at"], "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(ev.get("tz", "Asia/Seoul")))
            if now <= at <= now + timedelta(days=days):
                out.append((at, ev["name"]))
        return sorted(out)

    def run(self) -> None:
        now = datetime.now(timezone.utc)
        leads = list(self.c.get("remind_before_min", [60, 10])) + [0]
        for ev in self.c.get("list", []) or []:
            at = datetime.strptime(ev["at"], "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(ev.get("tz", "Asia/Seoul")))
            for lead in leads:
                t = at - timedelta(minutes=lead)
                key = f"cal:{ev['name']}:{ev['at']}:{lead}"
                if t <= now < t + timedelta(minutes=10) and not self.state.get(key):
                    if lead:
                        title = f"[일정] {ev['name']} {lead}분 전"
                        sev = "high" if lead <= 15 else "info"
                    else:
                        title = f"[일정] {ev['name']} 발표 시각"
                        sev = "high"
                    body = f"⏰ {kday(at)} KST\n변동성 커질 수 있어요. 결과는 뉴스·가격 알림으로 이어서 알려드려요."
                    if self.n.notify("calendar", sev, title, body):
                        self.state.set(key, 1)


# ════════════════════════════════════════════════════════════════
#  텔레그램 명령어
# ════════════════════════════════════════════════════════════════
HELP = (
    "<b>📟 명령어</b>\n"
    "/status 작동 상태\n"
    "/list 감시 종목\n"
    "/add TSLA [뉴스검색어] 종목 추가\n"
    "/del TSLA 종목 제외\n"
    "/price NVDA 현재가 조회\n"
    "/events 2주 내 일정\n"
    "/mute 2h 🔴 빼고 조용히 (30m, 2h, 1d)\n"
    "/unmute 음소거 해제"
)


class App:
    def __init__(self, cfg: dict, args):
        self.cfg, self.args = cfg, args
        self.started = time.time()
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        if not args.dry_run and (not token or not chat):
            sys.exit("❌ .env 에 TELEGRAM_BOT_TOKEN 과 TELEGRAM_CHAT_ID 를 넣어주세요. (README 참고)")
        self.state = State(BASE / "state.db")
        self.tg = Telegram(token, chat, dry_run=args.dry_run)
        self.n = Notifier(cfg, self.tg, self.state)
        self.health = Health(self.n)
        holdings = ", ".join(f"{s['symbol']}({s.get('name', '')})" for s in self.stocks())
        self.llm = LLMJudge(cfg, holdings)
        self.price = PriceMonitor(cfg, self.state, self.n)
        self.news = NewsMonitor(cfg, self.state, self.n, self.health, self.llm)
        self.sec = SecMonitor(cfg, self.state, self.n, self.health)
        self.cal = CalendarMonitor(cfg, self.state, self.n)
        self.last_run: dict[str, float] = {}

        sec_on = cfg.get("sec", {}).get("enabled", True)
        self.tasks = [
            ("가격", int(cfg.get("price", {}).get("interval_sec", 60)),
             lambda: self.price.run(self.stocks() + cfg.get("macro", []))),
            ("뉴스", int(cfg.get("news", {}).get("interval_sec", 120)), lambda: self.news.run(self.stocks())),
            ("일정", 30, self.cal.run),
        ]
        if sec_on:
            self.tasks.append(("SEC", int(cfg.get("sec", {}).get("interval_sec", 180)),
                               lambda: self.sec.run(self.stocks())))

    # ── 감시 목록 (config + /add 로 추가한 것 - /del 로 뺀 것) ──
    def stocks(self) -> list[dict]:
        base = [dict(s) for s in self.cfg.get("stocks", [])]
        known = {s["symbol"] for s in base}
        base += [e for e in self.state.get("extra_stocks", []) if e["symbol"] not in known]
        removed = set(self.state.get("removed_stocks", []))
        return [s for s in base if s["symbol"] not in removed]

    # ── 작업 실행 ──
    def run_task(self, name: str, fn) -> None:
        t0 = time.time()
        try:
            fn()
            if name == "가격":
                self.health.ok(PriceMonitor.name)
        except Exception as e:  # noqa: BLE001
            if name == "가격":
                self.health.fail(PriceMonitor.name, e)
            else:
                log.exception("[%s] 작업 오류", name)
        self.last_run[name] = time.time()
        log.debug("[%s] %.1fs", name, time.time() - t0)

    def heartbeat(self) -> None:
        hb = self.cfg.get("general", {}).get("heartbeat", "")
        if not hb:
            return
        now = now_kst()
        key = f"hb:{now:%Y-%m-%d}"
        if now.strftime("%H:%M") >= hb and not self.state.get(key):
            self.state.set(key, 1)
            n = self.state.count_sent(time.time() - 86400)
            ev = self.cal.upcoming(2)
            evs = "".join(f"\n· {at.astimezone(KST):%m/%d %H:%M} {esc(nm)}" for at, nm in ev)
            self.n.system(f"✅ 알리미 정상 작동 중 · 지난 24시간 알림 {n}건" + (f"\n📅 다가오는 일정{evs}" if evs else ""))

    def poll_commands(self) -> None:
        offset = self.state.get("tg_offset", 0)
        for u in self.tg.updates(offset):
            offset = max(offset, u["update_id"] + 1)
            msg = u.get("message") or u.get("edited_message") or {}
            if str(msg.get("chat", {}).get("id")) != self.tg.chat_id:
                continue  # 내 채팅방 외에는 무시
            if msg.get("date", 0) < self.started - 120:
                continue  # 봇 꺼져 있을 때 쌓인 옛 명령은 무시
            try:
                self.handle((msg.get("text") or "").strip())
            except Exception as e:  # noqa: BLE001
                self.tg.send(f"❌ 명령 처리 오류: {esc(e)}")
        self.state.set("tg_offset", offset)

    def handle(self, text: str) -> None:
        if not text.startswith("/"):
            return
        parts = text.split(maxsplit=2)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1] if len(parts) > 1 else ""
        if cmd in ("/start", "/help"):
            self.tg.send(HELP)
        elif cmd == "/status":
            up = int(time.time() - self.started)
            muted = self.state.get("muted_until", 0)
            mode = "☁️ GitHub Actions 모드 (약 5분 주기)" if getattr(self.args, "once", False) \
                else f"🟢 실행 {up // 3600}시간 {up % 3600 // 60}분째"
            lines = [mode,
                     f"감시 종목 {len(self.stocks())}개 + 지표 {len(self.cfg.get('macro', []))}개",
                     f"지난 24시간 알림 {self.state.count_sent(time.time() - 86400)}건",
                     f"AI 필터: {'켜짐' if self.llm.enabled else '꺼짐'}"]
            if muted > time.time():
                lines.append(f"🔕 음소거 ~ {kst_str(datetime.fromtimestamp(muted, KST))}")
            for name, ts in self.last_run.items():
                lines.append(f"· {name}: {int(time.time() - ts)}초 전 확인")
            bad = [k for k, v in self.health.fails.items() if v]
            if bad:
                lines.append("⚠️ 실패 중: " + ", ".join(bad[:6]))
            self.tg.send("\n".join(lines))
        elif cmd == "/list":
            rows = [f"· {esc(s['symbol'])} {esc(s.get('name', ''))}"
                    + (f" (+{', '.join(s.get('linked', []))})" if s.get("linked") else "") for s in self.stocks()]
            rows += [f"· {esc(m['symbol'])} {esc(m.get('name', ''))}" for m in self.cfg.get("macro", [])]
            self.tg.send("<b>📋 감시 목록</b>\n" + "\n".join(rows))
        elif cmd == "/add" and arg:
            sym = arg.upper()
            extra = [e for e in self.state.get("extra_stocks", []) if e["symbol"] != sym]
            entry = {"symbol": sym, "name": sym}
            if len(parts) > 2:
                entry["news_query"] = parts[2]
            extra.append(entry)
            self.state.set("extra_stocks", extra)
            self.state.set("removed_stocks", [x for x in self.state.get("removed_stocks", []) if x != sym])
            self.tg.send(f"➕ {esc(sym)} 추가했어요. 기존 뉴스는 건너뛰고 새 소식부터 알려드려요.")
        elif cmd == "/del" and arg:
            sym = arg.upper()
            self.state.set("extra_stocks", [e for e in self.state.get("extra_stocks", []) if e["symbol"] != sym])
            removed = set(self.state.get("removed_stocks", [])) | {sym}
            self.state.set("removed_stocks", sorted(removed))
            self.tg.send(f"➖ {esc(sym)} 감시에서 뺐어요.")
        elif cmd == "/price" and arg:
            self.tg.send(self.price.quick(arg.upper()))
        elif cmd == "/events":
            ev = self.cal.upcoming(14)
            self.tg.send("<b>📅 2주 내 일정</b>\n" + ("\n".join(
                f"· {kday(at)} {esc(nm)}" for at, nm in ev) or "없음"))
        elif cmd == "/mute":
            m = re.fullmatch(r"(\d+)\s*([mhd])", arg or "1h")
            if not m:
                self.tg.send("예: /mute 30m, /mute 2h, /mute 1d")
                return
            sec = int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
            self.state.set("muted_until", time.time() + sec)
            self.tg.send(f"🔕 {arg or '1h'} 동안 🔴 알림만 보낼게요.")
        elif cmd == "/unmute":
            self.state.set("muted_until", 0)
            self.tg.send("🔔 음소거 해제")
        else:
            self.tg.send(HELP)

    # ── 실행 모드 ──
    def run_once(self) -> None:
        for name, _, fn in self.tasks:
            self.run_task(name, fn)
        # 실행 사이(5분 남짓)에 보낸 명령도 처리하도록 기준 시각을 지난 실행 시점으로
        last = self.state.get("last_once_ts")
        self.started = (last + 120) if last else time.time()
        self.poll_commands()
        self.state.set("last_once_ts", time.time())
        self.heartbeat()
        self.state.prune()

    def run_forever(self) -> None:
        if self.cfg.get("general", {}).get("startup_message", True):
            self.n.system(f"🚀 알리미 시작 · 종목 {len(self.stocks())}개 감시 중\n/help 로 명령어 확인", silent=True)
        last_prune = 0.0
        while True:
            now = time.time()
            for name, interval, fn in self.tasks:
                if now - self.last_run.get(name, 0) >= interval:
                    self.run_task(name, fn)
            self.poll_commands()
            self.heartbeat()
            if now - last_prune > 6 * 3600:
                self.state.prune()
                last_prune = now
            time.sleep(3)


# ════════════════════════════════════════════════════════════════
#  점검 / 테스트
# ════════════════════════════════════════════════════════════════
def check(cfg: dict) -> None:
    print("── 텔레그램")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if token:
        try:
            _, d = Telegram(token, "").call("getMe")
            print("  ✅ 봇 이름:", d.get("result", {}).get("username") if d.get("ok") else d)
        except Exception as e:  # noqa: BLE001
            print("  ❌", e)
    else:
        print("  ❌ TELEGRAM_BOT_TOKEN 없음")
    print("  chat_id:", os.environ.get("TELEGRAM_CHAT_ID") or "❌ 없음 (README 2단계)")

    print("── 가격 (야후 파이낸스)")
    try:
        import yfinance as yf

        syms = [s["symbol"] for s in cfg.get("stocks", []) + cfg.get("macro", [])]
        df = yf.download(syms, period="5d", interval="1d", group_by="ticker", progress=False, multi_level_index=True)
        for s in syms:
            ser = close_series(df, s)
            print(f"  {'✅' if ser is not None else '❌'} {s}" + (f" {float(ser.iloc[-1]):,.2f}" if ser is not None else ""))
    except Exception as e:  # noqa: BLE001
        print("  ❌", e)

    print("── 뉴스 피드")
    dummy_state = State(Path(":memory:"))
    nm = NewsMonitor(cfg, dummy_state, None, None, LLMJudge({}, ""))  # type: ignore[arg-type]
    for f in nm.feeds(cfg.get("stocks", [])):
        try:
            p = fetch_feed(f["url"])
            top = p.entries[0].get("title", "")[:60] if p.entries else "(비어 있음)"
            print(f"  ✅ {f['name']}: {len(p.entries)}건 · {top}")
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {f['name']}: {e}")

    if cfg.get("sec", {}).get("enabled", True):
        print("── SEC 공시")
        ua = os.environ.get("SEC_USER_AGENT") or "stock-alert-bot admin@example.com"
        if "example.com" in ua:
            print("  ⚠️ .env 에 SEC_USER_AGENT(이름 이메일)를 넣어야 차단을 피할 수 있어요")
        for s in cfg.get("stocks", []):
            if not s.get("sec", True) or re.search(r"[\^=\-]", s["symbol"]):
                continue
            try:
                p = fetch_feed(SecMonitor.URL.format(t=s["symbol"]), headers={"User-Agent": ua})
                last = p.entries[0] if p.entries else {}
                print(f"  ✅ {s['symbol']}: 최근 {last.get('title', '-')[:50]}")
            except Exception as e:  # noqa: BLE001
                print(f"  ❌ {s['symbol']}: {e}")
            time.sleep(0.3)

    llm = LLMJudge(cfg, "")
    print("── AI 필터:", "켜짐" if llm.enabled else "꺼짐 (config.yaml llm.enabled + API 키)")


def send_samples(app: App) -> None:
    n = app.n
    n.notify("price", "critical", "[가격] IREN (IREN) 급락 -12.4%",
             "📉 정규장 · 현재 <b>23.10</b> (전일 종가 26.37)\n🔗 연관 보유: IRE <b>-24.6%</b> (8.12)\n"
             f"🕐 {kst_str()} KST · 샘플 메시지")
    n.notify("news", "high", "[뉴스] 인텔 (INTC)",
             "<b>Intel raises full-year guidance on data center demand</b>\n💬 📈 인텔, 데이터센터 수요로 연간 가이던스 상향 "
             "<i>(AI 8/10)</i>\n📰 Reuters · 방금\n샘플 메시지")
    n.notify("sec", "high", "[공시] 브로드컴 (AVGO) 8-K", "📄 2.02 실적 발표 / 9.01 재무제표·첨부\n샘플 메시지")
    n.notify("calendar", "high", "[일정] FOMC 금리 결정 10분 전", "⏰ 12/10(목) 04:00 KST\n샘플 메시지")


# ════════════════════════════════════════════════════════════════
def main() -> None:
    ap = argparse.ArgumentParser(description="주가 이벤트 텔레그램 알리미")
    ap.add_argument("--config", default=str(BASE / "config.yaml"))
    ap.add_argument("--once", action="store_true", help="한 번만 실행하고 종료")
    ap.add_argument("--check", action="store_true", help="연결 점검")
    ap.add_argument("--test", action="store_true", help="샘플 알림 전송")
    ap.add_argument("--dry-run", action="store_true", help="텔레그램 대신 콘솔 출력")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    load_dotenv(BASE / ".env")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  RotatingFileHandler(BASE / "alert.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")],
    )
    for noisy in ("yfinance", "urllib3", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # 윈도우 콘솔 이모지 깨짐 방지

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    if args.check:
        check(cfg)
        return
    app = App(cfg, args)
    if args.test:
        send_samples(app)
        print("샘플 알림 4개를 보냈어요. 텔레그램을 확인하세요.")
    elif args.once:
        app.run_once()
    else:
        try:
            app.run_forever()
        except KeyboardInterrupt:
            print("\n종료")


if __name__ == "__main__":
    main()
