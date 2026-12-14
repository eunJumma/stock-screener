# -*- coding: utf-8 -*-
"""
종목분석기 1단계 - 종목 요약 카드
- 네이버 금융 실제 데이터만 사용합니다. (가짜 데이터 없음)
- 데이터를 못 받으면 오류를 그대로 화면에 알려줍니다.
실행: run.bat 더블클릭
"""
import json
import re
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from pathlib import Path

VERSION = "2026-11-10 코스피·코스닥 지수 3분할 차트"     # 서버 켤 때 검은 창에 찍혀요 — 파일이 최신인지 확인용
PORT = 8765
HERE = Path(__file__).parent

# ── 기준봉 판정 기준 (은경님 전략) ── 여기 숫자만 바꾸면 기준이 바뀝니다
#   vol    : 거래량이 직전 20일 평균의 몇 배 이상
#   change : 캔들의 시가~종가 폭이 시가 대비 몇 % 이상인지
#   body   : 몸통 비율 (종가-시가)/(고가-저가) 이상이면 "꼬리 짧음"
#   exit_vol: 매도 신호 의심 — 거래량이 20일 평균의 몇 배 이상인데 주가가 못 오른 날
STOCK_RULES = {"vol": 2.0, "change": 10.0, "body": 0.6, "exit_vol": 3.0}   # 개별 종목용
INDEX_RULES = {"vol": 1.5, "change": 2.0,  "body": 0.6, "exit_vol": 2.0}   # 코스피·코스닥 지수용
LOOKBACK_DAYS = 240      # 최근 몇 거래일 안에서 기준봉을 찾을지

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# 지수: 네이버 차트에서 쓰는 이름
INDEXES = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}

# ───────────────── 종목 목록 (이름 검색용) ─────────────────
# 화면에 보이는 종목명(현대차, LS ELECTRIC)은 네이버 금융 시가총액 목록에서 받고,
# 회사 정식 이름(현대자동차, 엘에스일렉트릭)은 거래소 KIND 목록에서 받아 "별칭"으로 붙입니다.
# → 어느 이름으로 쳐도 찾아지고, 목록에는 종목명으로 보여요. stocks_v2.json 에 저장 (7일마다 새로 받음)
LIST_URL = "https://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13"
LIST_FILE = HERE / "stocks_v3.json"      # ETN 제외·회사 표시가 추가된 목록
LIST_MAX_AGE = 7 * 24 * 3600
STOCKS = None


def _clean(html):
    return re.sub(r"<[^>]+>", "", html).replace("&nbsp;", " ").strip()


def download_kind():
    req = urllib.request.Request(LIST_URL, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        text = r.read().decode("euc-kr", errors="ignore")
    heads = [_clean(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", text, re.S)]
    if "회사명" not in heads or "종목코드" not in heads:
        raise ValueError("상장법인 목록 형식이 예상과 다릅니다")
    i_name, i_code = heads.index("회사명"), heads.index("종목코드")
    i_mkt = heads.index("시장구분") if "시장구분" in heads else None
    stocks = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S):
        cells = [_clean(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) <= max(i_name, i_code):
            continue
        code = cells[i_code].upper()
        if code.isdigit():
            code = code.zfill(6)
        if not re.fullmatch(r"[0-9A-Z]{6}", code):
            continue
        stocks.append({"code": code, "name": cells[i_name],
                       "market": cells[i_mkt] if i_mkt is not None and len(cells) > i_mkt else ""})
    if not stocks:
        raise ValueError("상장법인 목록이 비어 있습니다")
    return stocks


def download_naver():
    """네이버 금융 시가총액 순 목록 (코스피·코스닥 전 종목, 화면용 종목명)"""
    stocks = []
    for market, label in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
        got = 0
        for page in range(1, 60):
            url = ("https://m.stock.naver.com/api/stocks/marketValue/%s?page=%d&pageSize=100"
                   % (market, page))
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            rows = data.get("stocks") or []
            for x in rows:
                code, name = (x.get("itemCode") or "").upper(), x.get("stockName") or ""
                if re.fullmatch(r"[0-9A-Z]{6}", code) and name:
                    stocks.append({"code": code, "name": name, "market": label})
            got += len(rows)
            total = data.get("totalCount") or 0
            if not rows or len(rows) < 100 or (total and got >= total):
                break
    if not stocks:
        raise ValueError("네이버 종목 목록이 비어 있습니다")
    return stocks


def download_stock_list():
    errors = []
    try:
        naver = download_naver()
    except Exception as e:
        naver = []
        errors.append("네이버: %s" % e)
    try:
        kind = {x["code"]: x for x in download_kind()}
    except Exception as e:
        kind = {}
        errors.append("KIND: %s" % e)
    if naver:
        naver = [x for x in naver if "ETN" not in x["name"].upper()]      # ETN은 목록에서 제외
        for x in naver:
            if kind:
                x["corp"] = x["code"] in kind          # 거래소 상장법인 목록에 있으면 회사, 없으면 ETF 등
            legal = kind.get(x["code"], {}).get("name")
            if legal and legal.replace(" ", "") != x["name"].replace(" ", ""):
                x["alias"] = legal                    # 예: 현대차 ← 현대자동차
        stocks = naver
    elif kind:
        print("네이버 목록을 못 받아 회사 정식 이름으로 대신 보여줍니다:", errors)
        stocks = [dict(x, corp=True) for x in kind.values()]
    else:
        raise ValueError(" / ".join(errors))
    LIST_FILE.write_text(json.dumps(stocks, ensure_ascii=False), encoding="utf-8")
    return stocks


def load_stock_list():
    global STOCKS
    if STOCKS is not None:
        return STOCKS
    import time
    fresh = LIST_FILE.exists() and time.time() - LIST_FILE.stat().st_mtime < LIST_MAX_AGE
    if not fresh:
        try:
            STOCKS = download_stock_list()
            return STOCKS
        except Exception as e:
            if not LIST_FILE.exists():
                raise ValueError("종목 목록을 받지 못했습니다: %s" % e)
            print("종목 목록 새로 받기 실패, 저장된 목록을 씁니다:", e)
    STOCKS = json.loads(LIST_FILE.read_text(encoding="utf-8"))
    return STOCKS


def search(q):
    q = q.replace(" ", "").lower()
    if not q:
        return []
    items = [{"code": k, "name": v, "market": "지수"} for k, v in INDEXES.items()]
    items += load_stock_list()
    scored = []
    for s in items:
        name = s["name"].replace(" ", "").lower()
        alias = (s.get("alias") or "").replace(" ", "").lower()
        code = s["code"].lower()
        if name == q or code == q or alias == q:
            rank = 0
        elif name.startswith(q) or code.startswith(q):
            rank = 1
        elif q in name:
            rank = 2
        elif alias and q in alias:                    # 정식 이름으로 찾은 경우
            rank = 3
        else:
            continue
        scored.append((rank, len(name), s))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [s for _, _, s in scored[:20]]


# ───────────────── 데이터 가져오기 ─────────────────
def fetch_daily(code, count=400):
    return fetch_chart(code, "day", count)


def fetch_monthly(code, count=60):
    """월봉 (네이버 차트 timeframe=month). 마지막 봉은 아직 안 끝난 이번 달이에요."""
    return fetch_chart(code, "month", count)


def fetch_monthly_full(code):
    """차트용 월봉 — 상장 이후 전체 (네이버 api.stock.naver.com, 📊 펀더멘탈과 같은 출처).
    fchart 월봉은 최근 120개월까지만 줘서 120·200·240 이평선이 안 그려져요.
    아주 옛날 자료 중 액면분할 반영이 안 된 달이 섞인 경우(한 달 새 10배 넘게 튐) 그 앞은 버립니다.
    실패하면 fchart 월봉(최근 120개월)으로 대신합니다."""
    try:
        end = datetime.now(KST).strftime("%Y%m%d") + "2359"
        # 지수는 index 경로로 받아야 해요 (item 경로는 지수 값을 100배로 줌: 코스피 5,202.48 → 520,248)
        kind = "index" if code in INDEXES else "item"
        url = ("https://api.stock.naver.com/chart/domestic/%s/%s/month"
               "?startDateTime=199001010000&endDateTime=%s" % (kind, code, end))
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=15) as r:
            rows = json.loads(r.read().decode("utf-8"))
        bars = []
        for x in rows:
            c = _num(x.get("closePrice")) or 0
            if c <= 0:
                continue
            o = _num(x.get("openPrice")) or 0
            h = _num(x.get("highPrice")) or 0
            l = _num(x.get("lowPrice")) or 0
            if o <= 0:
                o = h = l = c
            if bars and not (0.1 < o / bars[-1]["close"] < 10):
                bars = []
            bars.append({"date": x.get("localDate"), "open": o, "high": h, "low": l, "close": c,
                         "volume": _num(x.get("accumulatedTradingVolume")) or 0})
        if len(bars) >= 2:
            return bars
    except Exception:
        pass
    return fetch_monthly(code, 120)


def fetch_chart(code, timeframe, count):
    url = ("https://fchart.stock.naver.com/sise.nhn?symbol=%s"
           "&timeframe=%s&count=%d&requestType=0" % (code, timeframe, count))
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        text = r.read().decode("euc-kr", errors="ignore")
    bars = []
    for d in re.findall(r'data="([^"]+)"', text):
        p = d.split("|")
        if len(p) < 6 or not p[4] or p[4] == "null":
            continue
        bars.append({"date": p[0], "open": float(p[1]), "high": float(p[2]),
                     "low": float(p[3]), "close": float(p[4]), "volume": float(p[5])})
    return bars


MIN_MARKET_CAP = 3000      # 알림 대상 최소 시가총액 (억원)


# 수급 (외국인·기관 순매수)
#   days      : 최근 몇 거래일치를 합쳐서 볼지 (네이버가 주는 건 최대 10일)
#   require   : True 면 합계가 순매수인 종목만 알림, False 면 표시만 하고 거르지 않음
SUPPLY_RULES = {"days": 10, "require": True}


def fetch_supply(code):
    """네이버에서 최근 거래일의 외국인·기관 순매수를 읽어 합산합니다.

    네이버가 주는 값은 '순매수 수량(주)'과 '그날 종가'뿐이고, 순매수 금액은 주지 않아요.
    그래서 금액은  (그날 순매수 수량 x 그날 종가)  를 날마다 더한 **추정 금액**이에요.
    화면에도 '추정'이라고 그대로 표시해요.   (수량 단위: 주 / 금액 단위: 원)
    """
    req = urllib.request.Request("https://m.stock.naver.com/api/stock/%s/trend" % code,
                                 headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        rows = json.loads(r.read().decode("utf-8"))
    if not rows:
        raise ValueError("수급 자료가 비어 있습니다")
    use = rows[:SUPPLY_RULES["days"]]                    # 최신순으로 옴
    f = o = 0                                            # 순매수 수량 합계
    fa = oa = 0                                          # 순매수 추정 금액 합계
    for x in use:
        px = _num(x.get("closePrice")) or 0
        fq = _num(x.get("foreignerPureBuyQuant")) or 0
        oq = _num(x.get("organPureBuyQuant")) or 0
        f += fq
        o += oq
        fa += fq * px
        oa += oq * px
    return {"foreign": f, "organ": o, "sum": f + o, "both": f > 0 and o > 0,
            "foreign_amt": fa, "organ_amt": oa, "amt": fa + oa, "amt_est": True,
            "days": len(use), "from": use[-1].get("bizdate"), "to": use[0].get("bizdate")}


# 거래대금 (네이버 '거래상위' 목록 — stock.naver.com/market/stock/kr/stocklist/priceTop)
#   네이버가 당일 누적 거래대금을 그대로 주기 때문에 추정값이 아니에요. 단위: 원
#   전 종목을 받는 데 십여 초 걸려서, 받아둔 값을 TRADE_MAX_AGE 동안 다시 씁니다.
TRADE_MAX_AGE = 180                                        # 3분
TRADE = {"code": {}, "rank": {}, "at": 0, "date": "", "running": False, "error": ""}


def _tradetop_page(market, page):
    url = ("https://m.stock.naver.com/api/stocks/priceTop/%s?page=%d&pageSize=100"
           % (market, page))
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_trade_values():
    """코스피·코스닥 전 종목의 당일 누적 거래대금을 받습니다.
    → ({종목코드: 거래대금(원)}, {종목코드: 거래대금 순위 — 코스피·코스닥 합쳐서})"""
    vals, jobs = {}, []
    for market in ("KOSPI", "KOSDAQ"):
        first = _tradetop_page(market, 1)
        total = first.get("totalCount") or len(first.get("stocks") or [])
        last = min(60, -(-total // 100))                   # 올림 나눗셈
        jobs.append((market, 1, first))
        jobs += [(market, p, None) for p in range(2, last + 1)]

    def grab(job):
        market, page, data = job
        return market, page, (data if data is not None else _tradetop_page(market, page))

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for market, page, data in ex.map(grab, jobs):
            for x in (data.get("stocks") or []):
                c = (x.get("itemCode") or "").upper()
                v = _num(x.get("accumulatedTradingValueRaw"))
                if re.fullmatch(r"[0-9A-Z]{6}", c) and v is not None:
                    vals[c] = v
    if not vals:
        raise ValueError("거래대금 자료가 비어 있습니다")
    order = sorted(vals, key=lambda c: -vals[c])           # 코스피·코스닥을 합쳐서 다시 순위
    ranks = {c: i + 1 for i, c in enumerate(order)}
    return vals, ranks


def fill_trade_values():
    """거래대금을 백그라운드에서 받아 TRADE 에 담아 둡니다."""
    if TRADE["running"]:
        return
    TRADE.update(running=True, error="")
    try:
        vals, ranks = fetch_trade_values()
        TRADE.update(code=vals, rank=ranks, at=time.time(),
                     date=datetime.now(KST).strftime("%m-%d %H:%M"))
    except Exception as e:
        TRADE["error"] = str(e)
    finally:
        TRADE["running"] = False


def trade_fresh():
    return bool(TRADE["code"]) and time.time() - TRADE["at"] < TRADE_MAX_AGE


# 테마 분류 (네이버 상세테마 — stock.naver.com/market/stock/kr/theme)
THEME_FILE = HERE / "themes.json"
THEME_MAX_AGE = 7 * 24 * 3600            # 7일마다 새로 받음
THEMES = {"code": {}, "date": ""}        # 종목코드 → 테마 이름 목록
THEME_STATE = {"running": False, "done": 0, "total": 0, "error": ""}


def load_themes():
    if THEME_FILE.exists():
        try:
            d = json.loads(THEME_FILE.read_text(encoding="utf-8"))
            THEMES["code"] = d.get("code") or {}
            THEMES["date"] = d.get("date") or ""
        except Exception:
            pass


def themes_fresh():
    return bool(THEMES["code"]) and THEME_FILE.exists() \
        and time.time() - THEME_FILE.stat().st_mtime < THEME_MAX_AGE


def _theme_api(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_theme_list():
    """테마 목록 (번호·이름). 한 번에 100개씩 받아 옵니다."""
    out, page = [], 1
    while page <= 20:
        d = _theme_api("https://m.stock.naver.com/api/stocks/theme?page=%d&pageSize=100" % page)
        g = d.get("groups") or []
        out += g
        if len(g) < 100:
            break
        page += 1
    if not out:
        raise ValueError("테마 목록이 비어 있습니다")
    return out


def fetch_theme_stocks(no):
    """한 테마의 구성 종목코드 (pageSize 는 100이 한도)"""
    codes, page = [], 1
    while page <= 5:
        d = _theme_api("https://m.stock.naver.com/api/stocks/theme/%s?page=%d&pageSize=100" % (no, page))
        s = d.get("stocks") or []
        codes += [x.get("itemCode") for x in s if x.get("itemCode")]
        if len(s) < 100:
            break
        page += 1
    return codes


def fill_themes():
    """테마 264개의 구성 종목을 받아 종목→테마 지도를 만듭니다 (themes.json 에 저장)."""
    THEME_STATE.update(running=True, done=0, total=0, error="")
    try:
        themes = fetch_theme_list()
        THEME_STATE["total"] = len(themes)

        def one(t):
            try:
                return t.get("name"), fetch_theme_stocks(t.get("no"))
            except Exception:
                return t.get("name"), None

        by_code, fail = {}, 0
        with ThreadPoolExecutor(WORKERS) as ex:
            for i, (name, codes) in enumerate(ex.map(one, themes), 1):
                THEME_STATE["done"] = i
                if codes is None:
                    fail += 1
                    continue
                for c in codes:
                    by_code.setdefault(c, []).append(name)
        if fail > len(themes) * 0.5:
            raise ValueError("테마를 절반 넘게 읽지 못했습니다 (%d / %d)" % (fail, len(themes)))
        THEMES["code"] = by_code
        THEMES["date"] = datetime.now(KST).strftime("%Y-%m-%d")
        THEME_FILE.write_text(json.dumps(THEMES, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        THEME_STATE["error"] = str(e)
    finally:
        THEME_STATE["running"] = False


def themes_of(code):
    return THEMES["code"].get(code) or []


def fetch_market_cap(code):
    """네이버 금융에서 시가총액을 억원 단위 숫자로 읽습니다 (예: '1조 2,345억원' → 12345)."""
    req = urllib.request.Request("https://m.stock.naver.com/api/stock/%s/integration" % code,
                                 headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read().decode("utf-8"))
    text = ""
    for item in data.get("totalInfos") or []:
        if (item.get("code") or "") == "marketValue" or "시가총액" in (item.get("key") or ""):
            text = str(item.get("value") or "")
            break
    if not text:
        raise ValueError("시가총액 항목을 찾지 못했습니다")
    plain = text.replace(",", "").replace(" ", "")
    jo = re.search(r"([\d.]+)조", plain)
    eok = re.search(r"([\d.]+)억", plain)
    if not jo and not eok:
        raise ValueError("시가총액 값을 읽지 못했습니다: %s" % text)
    return (float(jo.group(1)) * 10000 if jo else 0) + (float(eok.group(1)) if eok else 0)


def fetch_name(code):
    if code in INDEXES:
        return INDEXES[code]
    try:
        req = urllib.request.Request(
            "https://m.stock.naver.com/api/stock/%s/basic" % code, headers=UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8")).get("stockName") or code
    except Exception:
        return code


# ───────────────── 지표 계산 ─────────────────
def sma(values, n):
    out = [None] * len(values)
    for i in range(n - 1, len(values)):
        out[i] = sum(values[i - n + 1:i + 1]) / n
    return out


def rsi(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag = sum(gains[:n]) / n
    al = sum(losses[:n]) / n
    out[n] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(closes)):
        ag = (ag * (n - 1) + gains[i - 1]) / n
        al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def bollinger(closes, n=20, k=2):
    mid = sma(closes, n)
    up, dn = [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]
        sd = (sum((x - mid[i]) ** 2 for x in w) / n) ** 0.5
        up[i], dn[i] = mid[i] + k * sd, mid[i] - k * sd
    return up, mid, dn


# ───────────────── 기준봉 판정 ─────────────────
def find_base_candles(bars, rules):
    """조건을 모두 만족하는 날을 기준봉으로 찾습니다."""
    found = []
    for i in range(21, len(bars)):
        b = bars[i]
        avg_vol = sum(x["volume"] for x in bars[i - 20:i]) / 20
        if avg_vol <= 0 or b["open"] <= 0:
            continue
        vol_ratio = b["volume"] / avg_vol
        change = (b["close"] / b["open"] - 1) * 100        # 캔들 시가~종가 폭
        rng = b["high"] - b["low"]
        body = (b["close"] - b["open"]) / rng if rng > 0 else 0
        if vol_ratio >= rules["vol"] and change >= rules["change"] and body >= rules["body"]:
            found.append({"index": i, "date": b["date"], "vol_ratio": round(vol_ratio, 2),
                          "change": round(change, 2), "body": round(body, 2),
                          "open": b["open"], "close": b["close"],
                          "high": b["high"], "low": b["low"], "volume": b["volume"]})
    return found


# ───────────────── 영업이익 (네이버 금융 재무) ─────────────────
def _num(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def fetch_finance(code, kind):
    """kind: 'annual'(연간) 또는 'quarter'(분기). 단위: 억원"""
    url = "https://m.stock.naver.com/api/stock/%s/finance/%s" % (code, kind)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read().decode("utf-8"))
    info = data.get("financeInfo") or data
    periods = info.get("trTitleList") or []
    rows = {(row.get("title") or "").strip(): row.get("columns") or {}
            for row in info.get("rowList") or []}
    if "영업이익" not in rows or not periods:
        raise ValueError("영업이익 항목을 찾지 못했습니다")
    out = []
    for t in periods:
        key = t.get("key")
        op = _num((rows["영업이익"].get(key) or {}).get("value"))
        margin = _num((rows.get("영업이익률", {}).get(key) or {}).get("value"))
        sales = _num((rows.get("매출액", {}).get(key) or {}).get("value"))
        out.append({"period": (t.get("title") or key or "").rstrip("."),
                    "value": op, "margin": margin, "sales": sales,
                    "estimate": t.get("isConsensus") == "Y"})   # Y = 증권사 예상치(컨센서스)
    return out


def trend_text(items, word):
    """실제 발표값만으로 연속 증가/감소를 말로 정리합니다 (예상치는 제외)."""
    vals = [x["value"] for x in items if not x["estimate"] and x["value"] is not None]
    if len(vals) < 2:
        return "%s 비교할 발표값이 부족해요" % word
    up = down = 0
    for a, b in zip(vals[::-1][1:], vals[::-1]):   # 최근부터 거꾸로
        if b > a and down == 0:
            up += 1
        elif b < a and up == 0:
            down += 1
        else:
            break
    if up:
        return "%s %d번 연속 증가" % (word, up)
    if down:
        return "%s %d번 연속 감소" % (word, down)
    return "%s 직전과 같음" % word


# 보여줄 개수: 실제 발표값은 연간 5년·분기 8분기(2년), 예상치는 있는 만큼 모두
SHOW_ACTUAL = {"annual": 5, "quarter": 8}


def _period(text):
    """'2025/12', '2025.12.', '202512' → '2025.12'"""
    m = re.search(r"(\d{4})\D?(\d{2})", text or "")
    return "%s.%s" % m.groups() if m else None


FNG_URL = "https://wcomp.fnguide.com/?c_id=AA&menu_type=01&cmp_cd=%s"


def parse_fnguide(html):
    """새 FnGuide Snapshot 페이지의 'Financial Highlight' 표(id=snpFinancial)를 읽습니다. 단위: 억원"""
    m = re.search(r'<table[^>]*id="snpFinancial".*?</table>', html, re.S)
    if not m:
        raise ValueError("FnGuide 페이지에서 Financial Highlight 표를 찾지 못했습니다")
    table = m.group(0)
    thead = re.search(r"<thead.*?</thead>", table, re.S).group(0)
    # 'Annual' 칸이 몇 개인지 (그 뒤는 분기)
    ann = re.search(r'colspan="(\d+)"[^>]*>\s*<div>\s*Annual', thead)
    n_ann = int(ann.group(1)) if ann else 0
    heads = [_clean(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", thead, re.S)]
    heads = [h for h in heads if re.search(r"\d{4}/\d{2}", h)]
    rows = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S):
        name = re.search(r"<button[^>]*>(.*?)</button>", tr, re.S)
        if name:
            rows[_clean(name.group(1))] = [_num(v) for v in re.findall(r'<td[^>]*title="([^"]*)"', tr)]
    op = rows.get("영업이익") or []
    op2 = rows.get("영업이익(발표기준)") or []          # 예상치(E)는 이 줄에만 들어 있어요
    margin = rows.get("영업이익률") or []
    sales = rows.get("매출액") or []
    if not heads or not (op or op2):
        raise ValueError("FnGuide 표에서 영업이익 줄을 찾지 못했습니다")
    get = lambda arr, i: arr[i] if i < len(arr) else None
    items = []
    for i, h in enumerate(heads):
        v = get(op, i)
        items.append({"period": _period(re.search(r"\d{4}/\d{2}", h).group(0)),
                      "value": v if v is not None else get(op2, i),
                      "margin": get(margin, i),
                      "sales": get(sales, i),
                      "estimate": "(E)" in h})
    return {"annual": items[:n_ann], "quarter": items[n_ann:]}


FNG_CONS_URL = "https://wcomp.fnguide.com/CompanyInfo/Consensus?c_id=AA&menu_type=01&cmp_cd=%s"


def parse_fng_consensus(html):
    """새 FnGuide 컨센서스 페이지의 연간 실적·추정(perforTrend)에서 영업이익을 읽습니다. 단위: 억원"""
    m = re.search(r"perforTrend\s*:\s*\{", html)
    if not m:
        raise ValueError("FnGuide 컨센서스 페이지에서 실적 추정 자료를 찾지 못했습니다")
    data, _ = json.JSONDecoder().raw_decode(html[m.end() - 1:])
    heads = data.get("header") or []
    row = next((r for r in data.get("data") or [] if (r.get("NAME") or "").strip() == "영업이익"), None)
    srow = next((r for r in data.get("data") or [] if (r.get("NAME") or "").strip() == "매출액"), None) or {}
    if not heads or not row:
        raise ValueError("FnGuide 컨센서스 자료에 영업이익 줄이 없습니다")
    out = []
    for h in heads:
        per = _period(h.get("YYMM"))
        if per:
            out.append({"period": per, "value": _num(row.get(h.get("CD"))), "margin": None,
                        "sales": _num(srow.get(h.get("CD"))),
                        "estimate": (h.get("EP_CHK") or "").strip() == "E"})
    return out


def fetch_fng_consensus(code):
    req = urllib.request.Request(FNG_CONS_URL % code, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        return parse_fng_consensus(r.read().decode("utf-8", errors="ignore"))


FNG_Q_URL = ("https://wcomp.fnguide.com/CompanyInfo/getCnsPerforTrendChart"
             "?cmp_cd=%s&consol_typ=C&freq_typ=Q&data_typ=%d")    # data_typ: 1 매출액, 2 영업이익


def parse_fng_quarter(text):
    """ACT_VAL(실적)이 있으면 실제값, 없고 CNS_VAL(추정)이 있으면 추정치로 씁니다. 단위: 억원"""
    rows = (json.loads(text).get("dataset") or {}).get("data") or []
    out = []
    for r in rows:
        per = _period(r.get("YYMM"))
        act, cns = _num(r.get("ACT_VAL")), _num(r.get("CNS_VAL"))
        if not per:
            continue
        if act is not None:
            out.append({"period": per, "value": act, "margin": None, "estimate": False})
        elif cns is not None:
            out.append({"period": per, "value": cns, "margin": None, "estimate": True})
    if not out:
        raise ValueError("FnGuide 분기 자료가 비어 있습니다")
    return out


def _fng_quarter_raw(code, typ):
    headers = dict(UA, Referer=FNG_CONS_URL % code, **{"X-Requested-With": "XMLHttpRequest"})
    req = urllib.request.Request(FNG_Q_URL % (code, typ), headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return parse_fng_quarter(r.read().decode("utf-8", errors="ignore"))


def fetch_fng_quarter(code):
    """분기 영업이익(필수) + 분기 매출액(영업레버리지용, 실패해도 영업이익은 그대로 보여줌)"""
    out = _fng_quarter_raw(code, 2)
    try:
        sales = {x["period"]: x["value"] for x in _fng_quarter_raw(code, 1)}
    except Exception:
        sales = {}
    for x in out:
        x["sales"] = sales.get(x["period"])
    return out


def parse_fng_profile(html):
    """FnGuide Snapshot 페이지에서 업종 표시와 기업 요약(한 줄 제목 + 설명)을 읽습니다."""
    labels, head, body = [], "", []
    g = re.search(r'<p class="stxt_group">(.*?)</p>', html, re.S)
    if g:
        labels = [_clean(x) for x in re.findall(r'<span[^>]*class="stxt[^"]*"[^>]*>(.*?)</span>', g.group(1), re.S)]
        labels = [x for x in labels if x and x != "|"]
    h = re.search(r'<h3 id="bizSummaryHeader">(.*?)</h3>', html, re.S)
    if h:
        head = _clean(h.group(1))
    c = re.search(r'<ul id="bizSummaryContent">(.*?)</ul>', html, re.S)
    if c:
        body = [_clean(x) for x in re.findall(r"<li>(.*?)</li>", c.group(1), re.S)]
        body = [x for x in body if x]
    if not (labels or head or body):
        raise ValueError("기업 요약을 찾지 못했습니다")
    return {"labels": labels, "headline": head, "summary": body}


def fetch_profile(code):
    req = urllib.request.Request(FNG_URL % code, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        return parse_fng_profile(r.read().decode("utf-8", errors="ignore"))


def merge_sources(sources, sales_out=None):
    """[(이름, 불러오기 함수), ...] 앞쪽 출처를 우선으로, 없는 기간만 뒤 출처로 채웁니다."""
    merged, used, errors = {}, [], []
    sales = {} if sales_out is None else sales_out   # 매출액: 기간별로 먼저 찾은 출처 값
    for name, load in sources:
        try:
            added = 0
            for x in load():
                per = _period(x["period"])
                if per and per not in sales and x.get("sales") is not None:
                    sales[per] = x["sales"]
                if per and per not in merged and x.get("value") is not None:
                    merged[per] = dict(x, period=per)
                    added += 1
            if added:
                used.append(name)
        except Exception as e:
            errors.append("%s: %s" % (name, e))
    for k in merged:
        merged[k]["sales"] = sales.get(k)
    return [merged[k] for k in sorted(merged)], used, errors


def fetch_fnguide(code):
    req = urllib.request.Request(FNG_URL % code, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        html = r.read().decode("utf-8", errors="ignore")
    return parse_fnguide(html)


def finance(code):
    result = {"code": code}
    snap = {}
    def snapshot(kind):                                # Snapshot 페이지는 한 번만 받아서 연간·분기에 같이 씀
        if "data" not in snap:
            snap["data"] = fetch_fnguide(code)
        return snap["data"][kind]
    plans = {
        "annual": [("FnGuide 컨센서스", lambda: fetch_fng_consensus(code)),
                   ("FnGuide", lambda: snapshot("annual")),
                   ("네이버 금융", lambda: fetch_finance(code, "annual"))],
        "quarter": [("FnGuide 컨센서스", lambda: fetch_fng_quarter(code)),
                    ("FnGuide", lambda: snapshot("quarter")),
                    ("네이버 금융", lambda: fetch_finance(code, "quarter"))],
    }
    for kind, word in (("annual", "연간"), ("quarter", "분기")):
        sales_all = {}
        items, used, errors = merge_sources(plans[kind], sales_all)
        if not items:
            result[kind] = {"error": "%s 영업이익 불러오기 실패: %s" % (word, " / ".join(errors) or "자료 없음")}
            continue
        lookup = {x["period"]: x["value"] for x in items}   # 증가율 계산용 (화면에 안 보이는 이전 기간 포함)
        actual = [x for x in items if not x["estimate"]][-SHOW_ACTUAL[kind]:]
        last = actual[-1]["period"] if actual else ""
        future = [x for x in items if x["estimate"] and x["period"] > last]   # 추정치는 있는 만큼 모두
        items = actual + future
        result[kind] = {"items": items, "trend": trend_text(items, word),
                        "n_actual": len(actual), "n_estimate": len(future), "lookup": lookup,
                        "sales_lookup": sales_all,           # 영업레버리지 계산용 (화면 밖 이전 기간 포함)
                        "source": ", ".join(used)}
    if is_excluded({"code": code, "name": fetch_name(code)}):
        result["screen"] = {"ok": False, "text": "우선주·스팩·ETN은 알림 대상에서 빠져요"}
    elif "items" in result["annual"]:
        ok, text, _ = explain_growth(result["annual"]["items"])
        try:
            cap = fetch_market_cap(code)
            if cap < MIN_MARKET_CAP:
                ok, text = [], "시가총액 %s억원 — 기준 %s억원 미만" % (format(round(cap), ","),
                                                                     format(MIN_MARKET_CAP, ","))
            else:
                text = "%s · 시가총액 %s억원" % (text, format(round(cap), ","))
        except Exception as e:
            ok, text = [], "시가총액을 확인하지 못했어요: %s" % e
        result["screen"] = {"ok": bool(ok), "text": text}
    return result


def analyze(code):
    bars = fetch_daily(code, 800)                  # 📊 펀더멘탈과 같은 800개
    if len(bars) < 30:
        raise ValueError("일봉 데이터를 충분히 받지 못했습니다 (받은 개수: %d). 종목코드를 확인해 주세요." % len(bars))

    closes = [b["close"] for b in bars]
    vols = [b["volume"] for b in bars]
    mas = {str(n): sma(closes, n) for n in (5, 10, 20, 60, 80, 120, 200, 240)}   # 📊 펀더멘탈과 같은 이평선
    bb_up, bb_mid, bb_dn = bollinger(closes)
    r = rsi(closes)
    r_valid = [x for x in r if x is not None]
    r_signal = sma(r_valid, 14)
    vol_ma = sma(vols, 20)

    last = len(bars) - 1
    today = bars[last]
    start = max(0, len(bars) - LOOKBACK_DAYS)
    rules = INDEX_RULES if code in INDEXES else STOCK_RULES
    bases = [c for c in find_base_candles(bars, rules) if c["index"] >= start]

    notes = []
    levels = None
    status = "최근 %d거래일 안에 기준봉이 없습니다" % LOOKBACK_DAYS
    tone = "neutral"

    if bases:
        base = bases[-1]
        bi = base["index"]
        after = bars[bi:last + 1]
        peak = max(after, key=lambda x: x["high"])
        peak_i = bi + after.index(peak)
        levels = {
            "head": base["close"],                       # 기준봉 머리(종가)
            "mid": round((base["open"] + base["close"]) / 2),
            "tail": base["open"],                        # 기준봉 꼬리(시가)
            "stop": base["low"],                         # 손절: 기준봉 저점 이탈
            "target": peak["high"],                      # 목표: 기준봉 이후 전고점
        }
        c = today["close"]
        days_since_peak = last - peak_i

        dead, dead_date, dead_i = base_dead(bars, base)
        won = lambda v: format(round(v), ",")
        if bi == last:
            # 기준봉이 오늘 나온 경우 — 오늘 봉의 저가는 곧 기준봉 자신의 저가라서
            # '꼬리를 찍었다'고 볼 수 없어요. 눌림은 내일부터 판단합니다. (알림 쪽도 같은 규칙)
            status = ("오늘 새 기준봉이 나왔습니다 (+%.1f%%, 거래량 %.1f배) — 눌림 여부는 내일부터 봐요"
                      % (base["change"], base["vol_ratio"]))
            tone = "watch"
        elif dead:
            # 저점을 한 번 이탈한 기준봉 — 다시 몸통 안으로 올라와도 '눌림'이 아니라 '재진입'
            re_in = base_reentry(bars, base, dead_i)
            ymd = "%s.%s.%s" % (dead_date[:4], dead_date[4:6], dead_date[6:])
            if re_in:
                status = ("%s 에 기준봉 저점 %s 을(를) 이탈했다가(최저 %s) "
                          "%s.%s.%s 에 몸통 %s~%s 안으로 다시 올라왔습니다 — %d일째 "
                          "(눌림이 아니라 재진입이에요)"
                          % (ymd, won(levels["stop"]), won(re_in["bottom"]),
                             re_in["date"][:4], re_in["date"][4:6], re_in["date"][6:],
                             won(levels["tail"]), won(levels["head"]), re_in["days"]))
            else:
                status = ("%s 에 기준봉 저점 %s 을(를) 이탈해서 이 기준봉은 이미 끝났습니다"
                          % (ymd, won(levels["stop"])))
            tone = "bad" if c < levels["stop"] else "watch"
        elif c < levels["stop"]:
            status, tone = "기준봉 저점을 이탈했습니다 (손절 구간)", "bad"
        elif c <= levels["head"]:
            bt = find_base_tail(bars, base, vol_ma)
            hi_after = after_base_high(bars, base)
            extra = ((" (그 뒤 최고 %s)" % won(hi_after))
                     if hi_after and hi_after > levels["head"] else "")
            if bt:
                status = ("기준봉 하단 %s 부근에서 %d일째 다지는 중입니다%s"
                          % (won(levels["tail"]), bt["days"], extra))
            elif today["low"] <= levels["tail"]:
                status = ("오늘 저가 %s 로 기준봉 하단 %s 을(를) 찍었습니다 (꼬리 눌림)%s"
                          % (won(today["low"]), won(levels["tail"]), extra))
            else:
                status = ("기준봉 몸통 %s~%s 안으로 눌렸습니다 (아직 하단까지는 안 왔어요)"
                          % (won(levels["tail"]), won(levels["head"])))
            tone = "good"
        elif peak_i < last and c < peak["high"]:
            status, tone = "기준봉 위에서 조정 중입니다 (고점 후 %d일)" % days_since_peak, "watch"
        else:
            status, tone = "기준봉 이후 상승 진행 중입니다", "watch"

        if vol_ma[last] and tone in ("good", "watch"):
            ratio = today["volume"] / vol_ma[last]
            if ratio < 1:
                notes.append("오늘 거래량이 20일 평균보다 적어요 (%.1f배) — 조용한 눌림" % ratio)
            else:
                notes.append("오늘 거래량이 20일 평균의 %.1f배예요" % ratio)

        # ⑤ 다음 기준봉이 이전보다 약하면 → 전고점 익절 고려
        if len(bases) >= 2:
            p, q = bases[-2], bases[-1]
            if q["volume"] < p["volume"] and (q["close"] - q["open"]) < (p["close"] - p["open"]):
                notes.append("최근 기준봉이 이전 기준봉보다 거래량·몸통 모두 작아요 — 전고점에서 익절 고려")

    md = lambda d: "%s.%s" % (d[4:6], d[6:])

    wb = find_weekly_base_tail(bars)
    if wb:
        notes.append("주봉 기준봉(%s.%s.%s, +%.0f%%)의 상단 %s에서 하단 %s까지 되돌아왔어요%s — 그 뒤 %d주째"
                     % (wb["date"][:4], wb["date"][4:6], wb["date"][6:], wb["change"],
                        format(round(wb["close"]), ","), format(round(wb["open"]), ","),
                        (" (그 뒤 최고 %s)" % format(round(wb["up_high"]), ","))
                        if wb["up_high"] and wb["up_high"] > wb["close"] else "",
                        wb["weeks"]))


    for kind, src, label in (("day", bars, "일봉"), ("week", to_weekly(bars), "주봉")):
        w = find_double_bottom(src, kind)
        if not w:
            continue
        where = ("목선 %s 아래에서 다지는 중" % format(round(w["neck"]), ",")
                 if w["state"] == "building"
                 else "%s 목선 %s 돌파" % (md(w["cross_date"]), format(round(w["neck"]), ",")))
        notes.append("%s 쌍바닥(%s)이에요 — 1차 %s · 2차 %s(1차보다 +%.1f%%), "
                     "2차 바닥 거래량은 1차의 %.2f배(적어야 정상), 2차 이후 반등 +%.1f%%에 거래량 %.1f배, "
                     "1차~2차 %d봉%s, %s"
                     % (label, w["shape"], md(w["date1"]), md(w["date2"]), w["gap"],
                        w["v2_ratio"], w["rebound"], w["v_up_ratio"], w["span"],
                        " · 장기 이평선 위" if w["above_ma"] else "", where))

    bt = find_bottom(bars)
    if bt and bt["in_zone"]:
        notes.append("%d거래일 전저점 %s(%s.%s.%s) 부근에서 깨지지 않고 버티는 중이에요 (전저점 다지기)"
                     % (BOTTOM_RULES["lookback"], format(round(bt["level"], 2), ","),
                        bt["date"][:4], bt["date"][4:6], bt["date"][6:]))

    bo = find_breakout(bars)
    if bo:
        notes.append("%s.%s.%s 전고점 %s 돌파 → 이후 고점 %s" % (bo["date"][:4], bo["date"][4:6], bo["date"][6:],
                     format(round(bo["level"], 2), ","), format(round(bo["peak"], 2), ",")))
        if bo["in_zone"]:
            notes.append("지금 돌파한 전고점 부근까지 되돌아왔어요 (전고점 돌파 눌림목)")

    # ⑥ 거래량은 폭발했는데 주가가 못 오른 날 (최근 5일)
    for i in range(max(21, last - 4), last + 1):
        if vol_ma[i - 1] and bars[i]["volume"] >= rules["exit_vol"] * vol_ma[i - 1]:
            ch = (bars[i]["close"] / bars[i - 1]["close"] - 1) * 100
            if ch < 1:
                notes.append("%s: 거래량 %.1f배인데 등락 %.1f%% — 매도 신호 의심"
                             % (bars[i]["date"], bars[i]["volume"] / vol_ma[i - 1], ch))

    view = max(0, len(bars) - LOOKBACK_DAYS)   # 처음 화면에 보여줄 범위 (최근 240봉)
    send = 0                                    # 차트 데이터는 받은 만큼 전부 보냄 → 휠로 축소하면 더 과거까지 보임
    rnd = lambda x: None if x is None else round(x, 2)
    return {
        "code": code,
        "name": fetch_name(code),
        "is_index": code in INDEXES,
        "date": today["date"],
        "close": today["close"],
        "change": round((today["close"] / bars[last - 1]["close"] - 1) * 100, 2),
        "status": status, "tone": tone, "notes": notes,
        "levels": levels, "tf": "day", "unit": "일", "word": "일봉",
        "focus": bases[-1]["date"] if bases else None,
        "breakout": {"level": bo["level"], "in_zone": bo["in_zone"]} if bo else None,
        "bottom": {"level": bt["level"], "in_zone": bt["in_zone"]} if bt else None,
        "bases": [dict({k: v for k, v in b.items() if k != "index"}, pos=b["index"] - send)
                  for b in bases],
        "default_n": len(bars) - view,
        "rsi": rnd(r[last]),
        "rsi_signal": rnd(r_signal[-1]) if r_signal else None,
        "ma": {k: rnd(v[last]) for k, v in mas.items()},
        "bb": {"up": rnd(bb_up[last]), "mid": rnd(bb_mid[last]), "dn": rnd(bb_dn[last])},
        "vol_ma20": rnd(vol_ma[last]),
        "rules": rules,
        "chart": {
            "bars": bars[send:],
            "ma": {k: [rnd(x) for x in v[send:]] for k, v in mas.items()},
            "bb_up": [rnd(x) for x in bb_up[send:]],
            "bb_dn": [rnd(x) for x in bb_dn[send:]],
        },
    }


def analyze_period(code, tf):
    """주봉(tf="week") / 월봉(tf="month") 차트와 기준봉 눌림 상태."""
    if tf == "week":
        daily = fetch_daily(code, 2700)      # 약 11년치
        bars = to_weekly(daily)[-525:]       # 📊 펀더멘탈과 같은 주봉 525개                        # 알림과 같은 방식(일봉을 주 단위로 묶음)
        R, word, unit, view_n = WBASE_RULES, "주봉", "주", 104
    else:
        bars = fetch_monthly_full(code)      # 상장 이후 전체 (📊 펀더멘탈과 같은 출처)
        R, word, unit, view_n = MBASE_RULES, "월봉", "달", 60
    if len(bars) < R["volavg"] + 3:
        raise ValueError("%s 데이터를 충분히 받지 못했습니다 (받은 개수: %d)" % (word, len(bars)))

    closes = [b["close"] for b in bars]
    vols = [b["volume"] for b in bars]
    mas = {str(n): sma(closes, n) for n in (5, 10, 20, 60, 80, 120, 200, 240)}   # 📊 펀더멘탈과 같은 이평선
    bb_up, bb_mid, bb_dn = bollinger(closes)
    r = rsi(closes)
    r_valid = [x for x in r if x is not None]
    r_signal = sma(r_valid, 14)
    vol_ma = sma(vols, 20)
    last = len(bars) - 1
    today = bars[last]
    view = max(0, len(bars) - view_n)          # 처음 화면에 보여줄 범위 (주봉 104개 · 월봉 60개)
    send = 0                                   # 차트 데이터는 받은 만큼 전부 보냄 → 휠로 축소하면 더 과거까지 보임
    won = lambda v: format(round(v), ",")
    ymd = ((lambda d: "%s.%s.%s" % (d[:4], d[4:6], d[6:])) if tf == "week"
           else (lambda d: "%s.%s" % (d[:4], d[4:6])))

    bases = [b for b in period_base_candles(bars, R) if b["index"] >= view]
    recent = period_base_candles(bars, R, max(R["volavg"] + 1, last + 1 - R["lookback"]))
    cur = find_period_base(bars, R)          # 알림과 같은 판정
    notes, levels, focus = [], None, None
    status, tone = "최근 %d%s 안에 %s 기준봉이 없습니다" % (R["lookback"], unit, word), "neutral"
    if recent:
        b = recent[-1]
        focus = b["date"]
        after = bars[b["index"]:last + 1]
        levels = {"head": b["close"], "mid": round((b["open"] + b["close"]) / 2), "tail": b["open"],
                  "stop": b["low"], "target": max(x["high"] for x in after)}
        ago = last - b["index"]
        broke = next((x for x in bars[b["index"] + 1:] if x["close"] < b["low"]), None)
        c = today["close"]
        if cur and cur["state"] == "tail":
            status, tone = ("%s 기준봉(%s) 하단 %s 부근까지 눌렸습니다 (꼬리 눌림) — 기준봉 뒤 %d%s째"
                            % (word, ymd(b["date"]), won(b["open"]), ago, unit)), "good"
        elif cur:
            status, tone = ("%s 기준봉(%s) 몸통 %s~%s 안으로 눌렸습니다 (하단까지는 아직) — 기준봉 뒤 %d%s째"
                            % (word, ymd(b["date"]), won(b["open"]), won(b["close"]), ago, unit)), "good"
        elif broke:
            status, tone = ("%s 기준봉(%s) 저점 %s 을(를) %s에 종가로 이탈했습니다"
                            % (word, ymd(b["date"]), won(b["low"]), ymd(broke["date"]))), "bad"
        elif ago > R["max_weeks"]:
            status, tone = ("%s 기준봉(%s) 뒤 %d%s이 지나 눌림으로 보지 않아요 (기준 %d%s 이내)"
                            % (word, ymd(b["date"]), ago, unit, R["max_weeks"], unit)), "neutral"
        elif c > b["close"]:
            status, tone = "%s 기준봉(%s) 위에서 움직이는 중입니다" % (word, ymd(b["date"])), "watch"
        else:
            status, tone = "%s 기준봉(%s) 기준으로 지켜보는 중입니다" % (word, ymd(b["date"])), "watch"
        notes.append("%s 기준봉 %s: 시가~종가 +%.0f%% · 거래량 직전 %d%s 평균의 %.1f배"
                     % (word, ymd(b["date"]), b["change"], R["volavg"], unit, b["vol_ratio"]))
    notes.append(("주봉 날짜는 그 주의 첫 거래일이에요." if tf == "week" else
                  "월봉은 '연.월'로 표시해요.") + " 마지막 봉은 아직 끝나지 않은 이번 %s입니다." % unit)

    rnd = lambda x: None if x is None else round(x, 2)
    return {
        "code": code, "name": fetch_name(code), "is_index": code in INDEXES, "tf": tf,
        "unit": unit, "word": word,
        "date": (daily if tf == "week" else fetch_daily(code, 2))[-1]["date"],   # 실제 마지막 거래일 (월봉 날짜는 그 달 1일로 와서 일봉에서 가져옴)
        "close": today["close"],
        "change": round((today["close"] / bars[last - 1]["close"] - 1) * 100, 2),
        "change_label": "지난주 종가 대비" if tf == "week" else "지난달 종가 대비",
        "status": status, "tone": tone, "notes": notes, "levels": levels, "focus": focus,
        "breakout": None, "bottom": None,
        "bases": [dict({k: v for k, v in b.items() if k != "index"}, pos=b["index"] - send) for b in bases],
        "default_n": len(bars) - view,
        "rsi": rnd(r[last]), "rsi_signal": rnd(r_signal[-1]) if r_signal else None,
        "ma": {k: rnd(v[last]) for k, v in mas.items()},
        "bb": {"up": rnd(bb_up[last]), "mid": rnd(bb_mid[last]), "dn": rnd(bb_dn[last])},
        "vol_ma20": rnd(vol_ma[last]),
        "rules": R,
        "chart": {"bars": bars[send:], "ma": {k: [rnd(x) for x in v[send:]] for k, v in mas.items()},
                  "bb_up": [rnd(x) for x in bb_up[send:]], "bb_dn": [rnd(x) for x in bb_dn[send:]]},
    }


# ───────────────── 로컬 서버 ─────────────────
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/chart":
            # 3분할 차트 (📊 펀더멘탈 pick_alert.py 차트봉과 같은 자료)
            q = parse_qs(u.query)
            code = (q.get("code") or [""])[0]; tf = (q.get("tf") or [""])[0]
            if not (code in INDEXES or re.fullmatch(r"[0-9A-Z]{6}", code)) or tf not in ("day", "week", "month"):
                d = {"error": "요청 값이 이상해요"}
            else:
                try: d = {"bars": chart_bars(code, tf)}
                except Exception as e: d = {"error": str(e)}
            return self._send(200, json.dumps(d, ensure_ascii=False).encode(), "application/json; charset=utf-8")
        if u.path in ("/", "/index.html"):
            self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/api/watch":
            after = int((parse_qs(u.query).get("after") or ["0"])[0] or 0)
            with LOCK:
                body = {k: v for k, v in WATCH.items() if k not in ("passed", "alerts", "pullback")}
                # 거래대금(당일 누적, 원)과 순위를 붙여서 보냄 — 못 받았으면 None
                body["pullback"] = [dict(a, value=TRADE["code"].get(a["code"]),
                                         vrank=TRADE["rank"].get(a["code"])) for a in WATCH["pullback"]]
                body["trade_date"] = TRADE["date"]
                body["passed_count"] = len(WATCH["passed"])
                body["alerts"] = [a for a in WATCH["alerts"] if a["id"] > after]
                body["rules"] = GROWTH_RULES
            self._send(200, json.dumps(body, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
        elif u.path == "/api/refresh":
            REFRESH.set()
            self._send(200, json.dumps({"ok": True}).encode(), "application/json; charset=utf-8")
        elif u.path == "/api/passed":
            with LOCK:
                passed = list(WATCH["passed"])
                alerted = {}
                for a in WATCH["pullback"]:
                    alerted.setdefault(a["code"], []).append(a["label"])
            if not THEME_STATE["running"] and not themes_fresh():
                threading.Thread(target=fill_themes, daemon=True).start()
            if not TRADE["running"] and not trade_fresh():
                threading.Thread(target=fill_trade_values, daemon=True).start()
            groups = {}
            for p in passed:
                row = {"code": p["code"], "name": p["name"], "pct": p.get("pct"),
                       "cap": p.get("cap"), "alerts": alerted.get(p["code"]) or [],
                       "value": TRADE["code"].get(p["code"]),      # 당일 거래대금(원)
                       "vrank": TRADE["rank"].get(p["code"])}      # 거래대금 순위
                names = themes_of(p["code"])
                if not names:
                    names = ["테마 없음" if THEMES["code"] else "테마 받는 중"]
                row["themes"] = len(themes_of(p["code"]))
                for t in names:
                    groups.setdefault(t, []).append(row)
            out = []
            for k, v in groups.items():
                stocks = sorted(v, key=lambda x: -(x["value"] or 0))   # 종목도 거래대금 많은 순
                out.append({"theme": k, "stocks": stocks,
                            "value": sum(x["value"] or 0 for x in stocks)})
            # 거래대금 합계가 큰 테마부터, "테마 없음"은 맨 뒤로
            out.sort(key=lambda g: (g["theme"] in ("테마 없음", "테마 받는 중"),
                                    -g["value"], -len(g["stocks"]), g["theme"]))
            self._send(200, json.dumps({"total": len(passed), "groups": out,
                                        "fund_date": WATCH["fund_date"],
                                        "theme_date": THEMES["date"],
                                        "theme": dict(THEME_STATE),
                                        "trade_date": TRADE["date"],
                                        "trade_running": TRADE["running"],
                                        "trade_error": TRADE["error"],
                                        "trade_count": len(TRADE["code"])},
                                       ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
        elif u.path == "/api/profile":
            code = (parse_qs(u.query).get("code") or [""])[0].strip().upper()
            try:
                body = fetch_profile(code)
            except Exception as e:
                body = {"error": "기업 요약 불러오기 실패: %s" % e}
            self._send(200, json.dumps(body, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
        elif u.path == "/api/finance":
            code = (parse_qs(u.query).get("code") or [""])[0].strip().upper()
            if code in INDEXES or not re.fullmatch(r"[0-9A-Z]{6}", code):
                body = {"error": "지수는 영업이익이 없어요"}
            else:
                body = finance(code)
            self._send(200, json.dumps(body, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
        elif u.path == "/api/search":
            q = (parse_qs(u.query).get("q") or [""])[0].strip()
            try:
                body = {"items": search(q)}
            except Exception as e:
                body = {"items": [], "error": str(e)}
            self._send(200, json.dumps(body, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
        elif u.path == "/api/analyze":
            code = (parse_qs(u.query).get("code") or [""])[0].strip().upper()
            if code not in INDEXES and not re.fullmatch(r"[0-9A-Z]{6}", code):
                return self._send(400, json.dumps({"error": "종목을 검색 목록에서 골라 주세요."},
                                  ensure_ascii=False).encode(), "application/json; charset=utf-8")
            tf = (parse_qs(u.query).get("tf") or ["day"])[0]
            try:
                data = analyze_period(code, tf) if tf in ("week", "month") else analyze(code)
                self._send(200, json.dumps(data, ensure_ascii=False).encode(),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(500, json.dumps({"error": "데이터 불러오기 실패: %s" % e},
                           ensure_ascii=False).encode(), "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, *a):
        pass


# ── 3분할 차트 자료 ──
_chart_cache = {}   # (코드, 봉) -> (받은 시각, 봉들)  1분 동안 재사용

def chart_bars(code, tf):
    """[[YYYY-MM-DD, 시가, 고가, 저가, 종가, 거래량], ...] 오래된 것부터 (pick_alert.py 차트봉과 같은 방법)
    일봉·주봉 = 네이버 fchart / 월봉 = 네이버 api.stock.naver.com 1990년부터 (fchart 월봉은 최근 120개월까지만 줌)"""
    hit = _chart_cache.get((code, tf))
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    def fetch(url):
        return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25).read()
    rows = []
    if tf == "month":
        try:
            end = datetime.now(KST).strftime("%Y%m%d") + "2359"
            kind = "index" if code in INDEXES else "item"     # 지수는 index 경로 (item 경로는 100배 값)
            for x in json.loads(fetch(f"https://api.stock.naver.com/chart/domestic/{kind}/{code}/month?startDateTime=199001010000&endDateTime={end}")):
                c = float(x.get("closePrice") or 0)
                if c <= 0: continue
                o, h, l = (float(x.get(k) or 0) for k in ("openPrice", "highPrice", "lowPrice"))
                if o <= 0: o = h = l = c
                dt = x["localDate"]
                if rows and not (0.1 < o / rows[-1][4] < 10): rows = []    # 액면분할 반영 안 된 옛날 자료는 버림
                rows.append([f"{dt[:4]}-{dt[4:6]}-{dt[6:]}", o, h, l, c, float(x.get("accumulatedTradingVolume") or 0)])
        except Exception:
            rows = []
    if len(rows) < 2:
        cnt = {"day": 800, "week": 525, "month": 300}[tf]
        t = fetch(f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe={tf}&count={cnt}&requestType=0").decode("euc-kr", "ignore")
        rows = []
        for m in re.finditer(r'data="([^"]+)"', t):
            p = m.group(1).split("|")
            if len(p) >= 6 and len(p[0]) == 8:
                try: o, h, l, c, v = (float(x) for x in p[1:6])
                except ValueError: continue
                if c <= 0: continue
                if o <= 0: o = h = l = c       # 거래 없던 날은 시가가 0으로 올 수 있어 종가로 채움
                rows.append([f"{p[0][:4]}-{p[0][4:6]}-{p[0][6:]}", o, h, l, c, v])
    _chart_cache[(code, tf)] = (time.time(), rows)
    return rows


# ───────────────── 눌림목 알림 (3단계) ─────────────────
# ① 전체 종목의 영업이익 추정치를 FnGuide에서 검사해 조건 통과 종목을 고릅니다
#    (7일에 한 번, 또는 GROWTH_RULES 숫자를 바꾸면 자동으로 다시 검사 → fundamentals.json)
# ② 통과 종목 중 주가가 기준봉 몸통(시가~종가) 안으로 내려온 종목을 찾습니다 (장중 5분마다)
# ③ 같은 기준봉으로는 한 번만 알립니다 (alerts_sent.json)
import threading
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

KST = timezone(timedelta(hours=9))
GROWTH_RULES = {
    "est_growth": 20.0,    # 추정치 좋음: 올해(첫 E) 예상 영업이익이 직전 실제 연도보다 몇 % 이상 증가 + 다음 해 E도 더 큼
}
CHECK_EVERY = 300          # 장중 확인 간격(초)
WORKERS = 4                # 동시에 요청하는 개수 (너무 늘리면 사이트에서 막을 수 있어요)
FUND_FILE = HERE / "fundamentals.json"
SCREEN_VERSION = 7         # 검사 방식이 바뀌면 숫자를 올려 자동으로 다시 검사
FUND_MAX_AGE = 7 * 24 * 3600
SENT_FILE = HERE / "alerts_sent.json"

WATCH = {"stage": "준비 중", "progress": "", "fund_date": None, "fund_total": 0, "passed": [],
         "pullback": [], "checked_at": None, "alerts": [], "next_id": 1}
LOCK = threading.Lock()


def _grew(cur, base):
    return (base > 0 and cur > base) or (base <= 0 < cur)


def explain_growth(annual):
    """연간 영업이익 목록으로 추정치 조건을 판정합니다
    → (통과 이유 목록, 설명 한 줄, 예상 증가율 %). 흑자전환은 정렬에서 맨 위로 가도록 아주 큰 값."""
    act = [x for x in annual if not x["estimate"] and x["value"] is not None]
    if not act:
        return [], "실제 영업이익 자료가 없어요", None
    est = [x for x in annual if x["estimate"] and x["value"] is not None and x["period"] > act[-1]["period"]]
    if not est:
        return [], "증권사 예상치(E)가 없어요", None
    base, e1 = act[-1]["value"], est[0]["value"]
    y0, y1 = act[-1]["period"][:4], est[0]["period"][:4]
    if base <= 0 and e1 <= 0:
        return [], "%s년 예상치도 적자예요 (%s)" % (y1, format(round(e1), ",")), None
    if base > 0:
        g = (e1 / base - 1) * 100
        if g < GROWTH_RULES["est_growth"]:
            return [], "%s년 예상 %+.0f%% (%s년 대비) — 기준 +%g%% 미만" % (y1, g, y0, GROWTH_RULES["est_growth"]), round(g, 1)
        why, pct = "%s년 예상 영업이익 +%d%%" % (y1, round(g)), round(g, 1)
    else:
        why, pct = "%s년 예상 영업이익 흑자전환" % y1, 1e9      # 흑자전환은 정렬 맨 위
    if len(est) >= 2 and est[1]["value"] <= e1:
        return [], "%s년 예상치가 %s년 예상치보다 작거나 같아요" % (est[1]["period"][:4], y1), pct
    return [why], why, pct


def growth_reason(fin):
    return explain_growth(fin.get("annual") or [])[0]


def screen_annual(code):
    """조건 검사용 연간 영업이익: FnGuide 컨센서스 페이지(추정치 여러 해)를 먼저 쓰고,
    FnGuide에 없는 연도만 네이버로 채웁니다. 둘 다 못 읽을 때만 '읽기 실패'로 셉니다."""
    items, used, errors = merge_sources([("FnGuide 컨센서스", lambda: fetch_fng_consensus(code)),
                                         ("네이버", lambda: fetch_finance(code, "annual"))])
    if not items:
        raise ValueError(" / ".join(errors) or "영업이익 자료가 없습니다")
    return items


def _set(**kw):
    with LOCK:
        WATCH.update(kw)


def screen_fundamentals():
    if FUND_FILE.exists() and time.time() - FUND_FILE.stat().st_mtime < FUND_MAX_AGE:
        data = json.loads(FUND_FILE.read_text(encoding="utf-8"))
        if data.get("rules") == GROWTH_RULES and data.get("version") == SCREEN_VERSION:   # 조건·방식이 바뀌었으면 다시 검사
            _set(passed=[x for x in data["passed"] if not is_excluded(x)],
                 fund_date=data["date"], fund_total=data.get("total", 0))
            return
    # ETF 등 회사가 아닌 종목(corp=False)은 영업이익이 없어 건너뜁니다
    stocks = [x for x in load_stock_list() if not is_excluded(x) and x.get("corp", True)]
    passed, fail = [], 0

    small = 0

    def one(st):
        try:
            cap = fetch_market_cap(st["code"])              # 시가총액부터 확인 (억원)
        except Exception:
            return st, ([], None, None), True
        if cap < MIN_MARKET_CAP:                            # 작은 종목은 영업이익을 읽지 않고 건너뜀
            return st, ([], None, cap), False
        try:
            reasons, _, pct = explain_growth(screen_annual(st["code"]))
            return st, (reasons, pct, cap), False
        except Exception:
            return st, ([], None, cap), True

    with ThreadPoolExecutor(WORKERS) as ex:
        for i, (st, (reasons, pct, cap), failed) in enumerate(ex.map(one, stocks), 1):
            fail += failed
            if cap is not None and cap < MIN_MARKET_CAP:
                small += 1
            if reasons:
                passed.append({"code": st["code"], "name": st["name"],
                               "reasons": reasons, "pct": pct, "cap": round(cap)})
            if i % 20 == 0 or i == len(stocks):
                _set(stage="시가총액·영업이익 검사 중 (처음 한 번은 오래 걸려요)",
                     progress="%d / %d 종목 · 통과 %d · 시총 미달 %d · 읽기 실패 %d"
                              % (i, len(stocks), len(passed), small, fail))
    if fail > len(stocks) * 0.5:
        raise ValueError("영업이익 자료를 절반 넘게 읽지 못했습니다 (%d / %d). 인터넷 연결이나 사이트 상태를 확인해 주세요."
                         % (fail, len(stocks)))
    if not passed:
        raise ValueError("통과 종목이 0개예요. 자료를 제대로 읽지 못한 것 같아 결과를 저장하지 않았어요.")
    date = datetime.now(KST).strftime("%Y-%m-%d")
    FUND_FILE.write_text(json.dumps({"date": date, "rules": GROWTH_RULES, "version": SCREEN_VERSION, "total": len(stocks), "failed": fail, "passed": passed},
                                    ensure_ascii=False), encoding="utf-8")
    _set(passed=passed, fund_date=date, fund_total=len(stocks))


# 전고점 돌파 후 눌림목
#   lookback : 돌파 전 며칠 동안의 최고가를 "전고점"으로 볼지
#   recent   : 최근 며칠 안에 돌파한 것만 볼지
#   min_run  : 돌파 뒤 전고점보다 몇 % 이상 더 올라갔다가 내려와야 "눌림"으로 볼지
#   zone_below / zone_above : 전고점 아래 몇 % ~ 위 몇 % 까지를 "전고점 부근"으로 볼지
BREAKOUT_RULES = {"lookback": 80, "recent": 40, "min_run": 5.0, "zone_below": 2.0, "zone_above": 3.0}


def is_excluded(st):
    """우선주(종목코드 끝자리가 0이 아님)·스팩·ETN은 검사하지 않습니다."""
    return st["code"][-1] != "0" or "스팩" in st["name"] or "ETN" in st["name"].upper()


def find_breakout(bars):
    """최근 전고점 돌파(처음 넘어선 날)를 찾고, 오늘 주가가 전고점 부근으로 되돌아왔는지 봅니다."""
    R = BREAKOUT_RULES
    last, lb = len(bars) - 1, R["lookback"]
    if last < lb + 2:
        return None
    prior = lambda k: max(x["high"] for x in bars[k - lb:k])
    for k in range(last - 1, max(lb + 1, last - R["recent"]) - 1, -1):
        level = prior(k)
        if bars[k]["close"] > level and bars[k - 1]["close"] <= prior(k - 1):
            peak = max(x["high"] for x in bars[k:last + 1])
            lo = level * (1 - R["zone_below"] / 100)
            hi = level * (1 + R["zone_above"] / 100)
            c = bars[last]["close"]
            in_zone = (last - k >= 2 and peak >= level * (1 + R["min_run"] / 100)
                       and lo <= c <= hi and c < peak)
            return {"index": k, "date": bars[k]["date"], "level": level, "peak": peak,
                    "lo": lo, "hi": hi, "in_zone": in_zone}
    return None


# RSI 30 근접
#   target/band : RSI(14)가 30 ± 5 (25~35) 안에 들어오면 알림
RSI_RULES = {"target": 30.0, "band": 5.0}


# 볼린저밴드 하한선 이탈
#   period/k  : 볼린저밴드 계산 기준 (20일, 2배 표준편차) — 차트와 같은 설정
#   recent    : 종가가 하한선 아래로 "처음" 내려간 날이 최근 며칠 안이어야 알림
BOLL_RULES = {"period": 20, "k": 2, "recent": 3}


# 기준봉 몸통 아래쪽(꼬리 부근)에서 다지는 중
#   zone     : 몸통(시가~종가)의 아래쪽 몇 %까지를 "꼬리 부근"으로 볼지
#   days     : 며칠 연속으로 그 구간 안에 머물러야 "다지기"로 볼지
#   vol_max  : 그 기간 평균 거래량이 20일 평균의 몇 배 이하여야 하는지 (조용한 다지기)
#   near     : "하단까지 내려왔다" 판정 — 현재가가 기준봉 하단(시가) ±몇 % 안이어야
#   days     : 그 자리에서 며칠 연속 버티면 "다지기"로 볼지
#   vol_max  : 그 며칠 평균 거래량이 20일 평균의 몇 배 이하여야 "조용한" 다지기인지
BASETAIL_RULES = {"near": 2.0, "days": 3, "vol_max": 1.0}


# 주봉 기준봉 꼬리 눌림
#   change   : 주봉 기준봉: 그 주 캔들의 시가~종가 폭이 시가 대비 몇 % 이상인지
#   vol      : 그 주 거래량이 직전 10주 평균의 몇 배 이상인지
#   body     : 몸통 비율 (종가-시가)/(고가-저가) — 꼬리가 짧고 깔끔한 주봉
#   volavg   : 거래량 평균을 몇 주로 낼지
#   lookback : 최근 몇 주 안에서 기준봉을 찾을지
#   max_weeks: 기준봉 이후 몇 주 안까지만 눌림으로 볼지
#   zone     : 몸통(시가~종가)의 아래쪽 몇 %까지를 "꼬리 부근"으로 볼지
#   near     : "하단까지 내려왔다" 판정 — 이번 주 종가가 기준봉 하단(시가) ±몇 % 안이어야
WBASE_RULES = {"change": 30.0, "vol": 2.0, "body": 0.6, "volavg": 10,
               "lookback": 40, "max_weeks": 20, "near": 2.0}

# 월봉 기준봉 (주봉과 같은 방식, 단위만 "달")
#   change   : 그 달 캔들의 시가~종가 폭이 시가 대비 몇 % 이상인지
#   vol      : 그 달 거래량이 직전 volavg개월 평균의 몇 배 이상인지
#   body     : 몸통 비율 (꼬리가 짧고 깔끔한 월봉)
#   lookback : 최근 몇 달 안에서 기준봉을 찾을지
#   max_weeks: 기준봉 이후 몇 달 안까지만 눌림으로 볼지 (이름은 주봉과 같이 씀)
#   near     : 꼬리 눌림 판정 — 이번 달 종가가 기준봉 하단(시가) ±몇 % 안
MBASE_RULES = {"change": 30.0, "vol": 2.0, "body": 0.6, "volavg": 6,
               "lookback": 24, "max_weeks": 12, "near": 2.0}


def find_weekly_base_tail(bars):
    """주봉 기준봉 꼬리 눌림만 돌려줍니다 (종목 분석 화면 설명용)."""
    r = find_period_base(to_weekly(bars), WBASE_RULES)
    return r if r and r["state"] == "tail" else None


def period_base_candles(weeks, R, start=None):
    """주봉(또는 월봉) 기준봉 후보를 모두 찾습니다. 현재 주(달)는 아직 안 끝나서 제외."""
    last = len(weeks) - 1
    start = R["volavg"] + 1 if start is None else start
    out = []
    for i in range(max(start, R["volavg"] + 1), last):
        w = weeks[i]
        avg = sum(x["volume"] for x in weeks[i - R["volavg"]:i]) / R["volavg"]
        if avg <= 0 or w["open"] <= 0:
            continue
        change = (w["close"] / w["open"] - 1) * 100       # 캔들 시가~종가 폭
        rng = w["high"] - w["low"]
        body = (w["close"] - w["open"]) / rng if rng > 0 else 0
        if change >= R["change"] and w["volume"] >= avg * R["vol"] and body >= R["body"]:
            out.append(dict(w, index=i, change=change, vol_ratio=w["volume"] / avg))
    return out


def find_period_base(weeks, R):
    """주봉(또는 월봉)에서 기준봉을 찾고, 지금 어디까지 눌렸는지 봅니다.
    state: "tail" = 몸통 아래쪽 꼬리(하단=시가) 부근까지 눌림
           "body" = 몸통(시가~종가) 안으로 눌림 (하단까지는 아직)
    기준봉 저점을 종가로 깬 적이 있으면 None."""
    last = len(weeks) - 1
    if last < R["volavg"] + 2:
        return None

    found = period_base_candles(weeks, R, max(R["volavg"] + 1, last + 1 - R["lookback"]))
    base = found[-1] if found else None

    if not base or last - base["index"] > R["max_weeks"]:
        return None
    if any(weeks[j]["close"] < base["low"] for j in range(base["index"] + 1, last + 1)):
        return None                                     # 기준봉 저점을 깬 적 있으면 제외

    if base["close"] - base["open"] <= 0:
        return None
    after = weeks[base["index"] + 1:]
    up_high = max((w["high"] for w in after), default=None)   # 기준봉 뒤 최고가 (설명용)

    if base["index"] == last:
        return None
    n = R["near"] / 100
    lo, hi = base["open"] * (1 - n), base["open"] * (1 + n)
    c = weeks[last]["close"]
    if weeks[last]["low"] <= base["open"] or lo <= c <= hi:
        state = "tail"  # 이번 주(달) 저가가 하단을 찍었거나, 종가가 하단 부근
    elif base["open"] <= c <= base["close"]:
        state = "body"  # 몸통 안 (하단까지는 아직)
    else:
        return None
    return {"state": state, "lo": lo, "hi": hi, "low": base["low"], "open": base["open"], "close": base["close"],
            "date": base["date"], "change": base["change"], "vol_ratio": base["vol_ratio"],
            "weeks": last - base["index"], "up_high": up_high}


def base_tail_zone(base):
    """기준봉 하단(= 몸통 아래 = 시가) 부근 구간. (아래, 위) 가격을 돌려줍니다."""
    if base["close"] - base["open"] <= 0:
        return None
    n = BASETAIL_RULES["near"] / 100
    return base["open"] * (1 - n), base["open"] * (1 + n)


def after_base_high(bars, base):
    """기준봉 다음 날부터 지금까지의 최고가. (판정 조건이 아니라 참고용 설명)"""
    after = bars[base["index"] + 1:]
    return max((x["high"] for x in after), default=None)


def base_dead(bars, base):
    """기준봉이 이미 '끝났는지' 봅니다.

    기준봉 다음 날부터 지금까지 종가가 한 번이라도 기준봉 저점 아래로 내려갔으면
    그 기준봉은 손절로 끝난 것이에요. 한참 뒤에 아래에서 다시 몸통 안으로 올라와도
    그건 눌림이 아니라 '다른 흐름'이라서 눌림 알림을 내지 않습니다.
    → (끝났는지, 이탈한 날짜)

    예) 삼성전기 기준봉 2026-05-28 (하단 1,589,000 / 저점 1,554,000)
        6/8  저가 1,552,000 으로 하단을 찍고 반등  → 이게 꼬리 눌림 자리
        7/8  종가 1,479,000 으로 저점 이탈        → 여기서 이 기준봉은 끝
        10/6 다시 몸통 안으로 올라옴              → 눌림 아님 (알림 없음)
    """
    for i in range(base["index"] + 1, len(bars)):
        if bars[i]["close"] < base["low"]:
            return True, bars[i]["date"], i
    return False, None, None


def base_reentry(bars, base, dead_i):
    """저점을 이탈한 뒤, '아래에서' 기준봉 몸통(시가~종가) 안으로 올라온 날.
    - 저점 이탈 뒤 종가가 몸통 위(머리 = 기준봉 종가 위)로 올라간 적이 있으면,
      그 뒤 몸통으로 내려온 건 '위에서 들어온 것'이라 재진입이 아니에요.
    - 다시 저점 아래로 빠지면 처음부터 다시 셉니다.
    - 지금도 몸통 안이어야 해요.
    → (들어온 날짜, 그 뒤 며칠째, 그 사이 최저가) / 아니면 None"""
    last = len(bars) - 1
    c = bars[last]["close"]
    if not (base["open"] <= c <= base["close"]):
        return None                                   # 지금 몸통 안이 아니면 아님
    back, above = None, False
    for i in range(dead_i + 1, last + 1):
        x = bars[i]["close"]
        if x < base["low"]:                           # 다시 저점 아래 → 처음부터
            back, above = None, False
        elif x > base["close"]:                       # 몸통 위로 올라감(고점 돌파) → 위에서 내려오는 건 제외
            back, above = None, True
        elif x >= base["open"]:                       # 몸통 안
            if back is None and not above:            # 아래에서 올라온 경우만
                back = i
        else:                                         # 저점~하단 사이 (몸통 아래)
            back = None
    if back is None:
        return None
    bottom = min(x["low"] for x in bars[base["index"] + 1:back + 1])
    return {"date": bars[back]["date"], "days": last - back, "bottom": bottom}


def find_base_tail(bars, base, vol_ma):
    """기준봉 하단 부근에서 며칠째 조용히 버티는 중인지 봅니다."""
    R = BASETAIL_RULES
    last = len(bars) - 1
    zone = base_tail_zone(base)
    if not zone:
        return None
    lo, hi = zone
    start = last - R["days"] + 1
    if start <= base["index"]:                               # 기준봉 다음 날부터 세야 함
        return None
    win = bars[start:last + 1]
    if not all(lo <= x["close"] <= hi for x in win):         # 며칠 연속 하단 부근
        return None
    if base_dead(bars, base)[0]:                             # 저점을 깬 적 있으면 끝난 기준봉
        return None                                          # (재진입은 '기준봉 재진입'으로 따로 알려요)
    avg = sum(x["volume"] for x in win) / len(win)
    ref = vol_ma[last]
    if ref is None or avg > ref * R["vol_max"]:              # 조용해야 다지기
        return None
    return {"lo": lo, "hi": hi, "days": R["days"], "vol_ratio": avg / ref}


# 기준봉 저점 이탈 (손절 기준)
#   recent_days : 종가가 기준봉 저점 아래로 "처음" 내려간 날이 최근 며칠 안이어야 알림
BASEBREAK_RULES = {"recent_days": 3}


# 전저점 다지기
#   lookback  : 최근 window일을 뺀, 그 전 며칠 동안의 최저가를 "전저점"으로 볼지
#   window    : 최근 며칠 동안의 움직임으로 "다지는 중"인지 볼지
#   touch     : 최근 window일 안에 저가가 전저점 +몇 % 안까지 내려와 닿았는지
#   break     : 최근 window일 동안 종가가 전저점 -몇 % 아래로 내려간 날이 없어야 함 (이탈하면 제외)
#   zone_above: 오늘 종가가 전저점 +몇 % 안에 있어야 함 (이미 많이 오르면 제외)
BOTTOM_RULES = {"lookback": 80, "window": 10, "touch": 3.0, "break": 3.0, "zone_above": 5.0}


def find_bottom(bars):
    """80거래일 전저점 부근에서 깨지지 않고 버티는 중인지 봅니다."""
    R = BOTTOM_RULES
    last, lb, w = len(bars) - 1, R["lookback"], R["window"]
    if last + 1 < lb + w:
        return None
    past = bars[last + 1 - w - lb:last + 1 - w]
    low = min(past, key=lambda x: x["low"])
    level = low["low"]
    win = bars[last + 1 - w:]
    lo = level * (1 - R["break"] / 100)
    hi = level * (1 + R["zone_above"] / 100)
    touched = min(x["low"] for x in win) <= level * (1 + R["touch"] / 100)
    broken = any(x["close"] < lo for x in win)
    c = bars[last]["close"]
    return {"level": level, "date": low["date"], "lo": lo, "hi": hi,
            "in_zone": touched and not broken and lo <= c <= hi}


# 이평선 수렴 (저점을 다진 뒤 5·10·20·60·120일선이 모이는 중)
#   periods     : 볼 이평선들
#   spread      : 가장 높은 선과 낮은 선의 차이가 현재가의 몇 % 이내면 "수렴"
#   narrow_days : 며칠 전보다 폭이 좁아졌는지 비교할 기간
#   lookback    : 직전 고점과 저점을 찾을 기간
#   low_min_gap : 저점을 만든 뒤 최소 며칠은 지났어야 함
MACONV_RULES = {"periods": [5, 10, 20, 60, 120], "spread": 5.0,
                "narrow_days": 10, "lookback": 120, "low_min_gap": 5}


def find_ma_convergence(bars):
    """저점을 다진 뒤 이평선들이 좁게 모이고, 그 폭이 줄어드는 중인지 봅니다."""
    R = MACONV_RULES
    closes = [x["close"] for x in bars]
    last = len(closes) - 1
    if last < max(R["periods"]) + R["narrow_days"]:
        return None

    seg = bars[-R["lookback"]:]                                  # 저점을 다진 뒤인지 확인
    peak = max(range(len(seg)), key=lambda i: seg[i]["high"])
    b1 = min(range(peak, len(seg)), key=lambda i: seg[i]["low"])
    if len(seg) - 1 - b1 < R["low_min_gap"]:                     # 저점이 너무 최근이면 아직 아님
        return None
    low = seg[b1]["low"]
    c = closes[last]
    if c < low:                                                  # 저점을 깨고 내려갔으면 제외
        return None

    mas = {n: sma(closes, n) for n in R["periods"]}
    def spread(i):
        vals = [mas[n][i] for n in R["periods"]]
        if any(v is None for v in vals) or closes[i] <= 0:
            return None
        return (max(vals) - min(vals)) / closes[i] * 100
    now, before = spread(last), spread(last - R["narrow_days"])
    if now is None or before is None:
        return None
    if now > R["spread"] or now >= before:                       # 좁고, 더 좁아지는 중이어야 함
        return None
    return {"spread": now, "before": before, "low": low, "low_date": seg[b1]["date"],
            "mas": {n: mas[n][last] for n in R["periods"]}, "close": c}


# 쌍바닥 (W 모양)
#   lookback : 최근 몇 개 봉 안에서 직전 고점과 쌍바닥을 찾을지 (일봉은 거래일, 주봉은 주)
#   pivot    : 앞뒤 몇 개 봉보다 낮아야 "바닥"으로 볼지
#   min_gap  : 1차 바닥과 2차 바닥 사이 최소 간격
#   tol      : 2차 바닥이 1차 바닥보다 최대 몇 % 까지 높아도 되는지 (낮으면 무효)
#   min_rise : 두 바닥 사이 반등 고점(목선)이 1차 바닥보다 몇 % 이상 높아야 하는지
#   recent   : (다지는 중일 때만) 2차 바닥이 최근 몇 개 봉 안에 있어야 하는지
#   break    : 2차 바닥 아래로 몇 % 넘게 종가가 내려가면 무효
#   cross_recent : 목선을 넘어선 날이 최근 몇 개 봉 안이어야 "돌파" 알림을 보낼지
#   tol      : 2차 바닥이 1차보다 "미세하게" 높은 정도의 한도 (%). 이보다 높으면 쌍바닥이 아님
#   bounce   : 2차 바닥에서 지지받은 것을 확인하는 기준 — 그 뒤 고가가 2차 바닥보다 몇 % 이상 올라와야
#   v2_max   : 2차 바닥 거래량이 1차 바닥 거래량의 몇 배 이하여야 하는지 (매도세 마름 — 핵심)
#   v_up     : 2차 바닥 이후 반등 최대 거래량이 2차 바닥 구간 평균의 몇 배 이상이어야 (거래량 실림)
#   v_break  : 목선 돌파봉 거래량이 20봉 평균의 몇 배 이상이어야 (거래량 없는 돌파는 가짜)
#   ma_long  : 짝퉁 배제용 장기 이평선 — 이 중 하나 위에 있거나, 1차~2차 간격이 min_span 이상이어야
#   min_span : 1차~2차 바닥 사이가 몇 봉 이상이면 "오래 걸려 만든 쌍바닥"으로 인정
DOUBLE_RULES = {
    "day":  {"lookback": 120, "pivot": 3, "min_gap": 10, "tol": 5.0,
             "min_rise": 7.0, "recent": 20, "break": 3.0, "cross_recent": 3,
             "bounce": 3.0, "v2_max": 0.8, "v_up": 1.5, "v_break": 1.8,
             "ma_long": [60, 120], "min_span": 20},
    "week": {"lookback": 60,  "pivot": 2, "min_gap": 4,  "tol": 6.0,
             "min_rise": 10.0, "recent": 8,  "break": 4.0, "cross_recent": 2,
             "bounce": 4.0, "v2_max": 0.8, "v_up": 1.5, "v_break": 1.8,
             "ma_long": [12, 26], "min_span": 8},
}


def to_weekly(bars):
    """일봉을 주봉으로 묶습니다 (그 주의 시가·고가·저가·종가·거래량)."""
    import datetime
    weeks, key_prev = [], None
    for b in bars:
        d = datetime.date(int(b["date"][:4]), int(b["date"][4:6]), int(b["date"][6:8]))
        key = d.isocalendar()[:2]
        if key != key_prev:
            weeks.append({"date": b["date"], "open": b["open"], "high": b["high"],
                          "low": b["low"], "close": b["close"], "volume": b["volume"]})
            key_prev = key
        else:
            w = weeks[-1]
            w["high"] = max(w["high"], b["high"])
            w["low"] = min(w["low"], b["low"])
            w["close"] = b["close"]
            w["volume"] += b["volume"]
    return weeks


def find_double_bottom(bars, kind):
    """추세가 꺾인 뒤(직전 고점 이후) 새로 만든 저점이 1차 바닥,
    그 뒤에 생긴 저점(여럿이면 가장 최근)이 2차 바닥.
    2차가 1차보다 같거나 높고, 아직 목선 아래에서 다지는 중이면 쌍바닥으로 봅니다."""
    R = DOUBLE_RULES[kind]
    seg = bars[-R["lookback"]:]
    n, k = len(seg), R["pivot"]
    last = n - 1
    if n < R["min_gap"] + 2 * k + 2:
        return None

    peak = max(range(n), key=lambda i: seg[i]["high"])            # 하락이 시작된 직전 고점
    if last - peak < R["min_gap"]:                                # 고점이 너무 최근이면 아직 아님
        return None
    b1 = min(range(peak, n), key=lambda i: seg[i]["low"])         # 1차 = 고점 이후 새로 만든 저점
    l1 = seg[b1]["low"]
    if last - b1 < R["min_gap"]:
        return None

    lows = [i for i in range(b1 + R["min_gap"], n - k)            # 1차 이후에 생긴 저점들
            if i >= k
            and all(seg[i]["low"] <= seg[j]["low"] for j in range(i - k, i + k + 1))
            and seg[i]["low"] < seg[i - k]["low"] and seg[i]["low"] < seg[i + k]["low"]]
    if not lows:
        return None
    b2 = lows[-1]                                                 # 2차 = 가장 최근 저점
    l2 = seg[b2]["low"]
    if l2 < l1 or (l2 - l1) / max(l1, 1e-9) * 100 > R["tol"]:     # 2차는 1차와 같거나 조금 높아야
        return None

    neck = max(x["high"] for x in seg[b1:b2 + 1])                 # 두 바닥 사이 반등 고점 = 목선
    if (neck / l1 - 1) * 100 < R["min_rise"]:
        return None
    floor = l2 * (1 - R["break"] / 100)
    if any(x["close"] < floor for x in seg[b2:]):                 # 2차 바닥 이탈이면 무효
        return None
    c = seg[last]["close"]
    if c < floor:
        return None

    # 2차 바닥에서 지지받은 것을 확인 — 그 뒤로 실제로 올라왔고, 지금도 2차 바닥 위
    after = seg[b2 + 1:]
    if not after:
        return None
    rebound = (max(x["high"] for x in after) / l2 - 1) * 100
    if rebound < R["bounce"] or c <= l2:
        return None

    # 거래량 ① 2차 바닥은 1차 바닥보다 거래량이 적어야 정상 (매도세 마름)
    around = lambda i: [x["volume"] for x in seg[max(0, i - 1):i + 2]]
    v1 = sum(around(b1)) / len(around(b1))
    v2 = sum(around(b2)) / len(around(b2))
    v2_ratio = v2 / v1 if v1 > 0 else 99
    if v2_ratio > R["v2_max"]:
        return None

    # 거래량 ② 2차 바닥에서 올라올 때는 거래량이 실려야 (지지 확인 신호)
    #    비교 기준 = 목선에서 2차 바닥까지 내려온 "거래량 마른 구간" (반등 거래량에 오염되지 않게)
    mid = max(range(b1, b2 + 1), key=lambda i: seg[i]["high"])
    quiet = [x["volume"] for x in seg[mid:b2 + 1]]
    quiet_v = sum(quiet) / len(quiet) if quiet else 0
    up_max = max(x["volume"] for x in after)
    v_up_ratio = up_max / quiet_v if quiet_v > 0 else 0
    if v_up_ratio < R["v_up"]:
        return None

    # 짝퉁 배제 — 장기 이평선 위이거나, 오래 걸려 만든 쌍바닥이어야
    closes = [x["close"] for x in seg]
    mas = {m: sma(closes, m)[last] for m in R["ma_long"]}
    above = any(v is not None and c > v for v in mas.values())
    span = b2 - b1
    if not above and span < R["min_span"]:
        return None
    if c <= neck:
        if last - b2 > R["recent"]:                               # 다지는 중이면 2차 바닥이 최근이어야
            return None
        state, cross_date = "building", None                      # 아직 목선 아래에서 다지는 중
    else:
        # 목선 돌파: 종가가 목선을 처음 넘어선 날이 최근 며칠 안이어야 함
        first = next((i for i in range(last, b2 - 1, -1) if seg[i]["close"] <= neck), None)
        cross = first + 1 if first is not None else b2
        if last - cross > R["cross_recent"]:
            return None
        vma = sma([x["volume"] for x in seg], 20)[cross]          # 거래량 없는 돌파는 가짜
        if vma is None or seg[cross]["volume"] < vma * R["v_break"]:
            return None
        state, cross_date = "breakout", seg[cross]["date"]
    gap = (l2 - l1) / max(l1, 1e-9) * 100
    shape = "짝궁등이형" if gap >= 0.5 else "평등형"              # 2차가 더 높으면 더 강한 신호
    return {"state": state, "cross_date": cross_date, "shape": shape,
            "gap": gap, "rebound": rebound, "v2_ratio": v2_ratio, "v_up_ratio": v_up_ratio,
            "span": span, "above_ma": above,
            "low1": l1, "low2": l2, "neck": neck, "floor": floor, "peak": seg[peak]["high"],
            "date1": seg[b1]["date"], "date2": seg[b2]["date"], "peak_date": seg[peak]["date"],
            "close": c}


def check_signals(code):
    """남긴 알림 7종(일·주·월봉 기준봉 눌림 / 꼬리 눌림, 기준봉 재진입, 전저점 다지기)을 확인합니다."""
    bars = fetch_daily(code, 300)          # 240거래일 + 거래량 평균용 이전 기간
    if len(bars) < 30:
        return []
    try:
        supply = fetch_supply(code)
    except Exception:
        supply = None                       # 못 읽으면 거르지 않고 "확인 못 함"으로 둠
    if supply and SUPPLY_RULES["require"] and supply["sum"] <= 0:
        return []                           # 외국인+기관 합계가 순매도면 알림 없음
    last = len(bars) - 1
    c, today = bars[last]["close"], bars[last]["date"]
    money = lambda v: format(round(v), ",")
    out = []

    # ── 일봉 기준봉 ──
    bases = [x for x in find_base_candles(bars, STOCK_RULES) if x["index"] >= len(bars) - LOOKBACK_DAYS]
    if bases and bases[-1]["index"] < last:              # 기준봉이 오늘이면 아직 눌림이 아님
        b = bases[-1]
        dead, dead_date, dead_i = base_dead(bars, b)   # 저점을 이탈한 기준봉이면 눌림 알림 없음
        if dead:
            re = base_reentry(bars, b, dead_i)
            # 재진입은 "최근 캔들" 기준: 가장 최근 봉(오늘)이 아래에서 몸통 안으로 올라온 날일 때만
            if re and re["days"] == 0:
                out.append({"type": "basereturn", "label": "기준봉 재진입", "zone_name": "기준봉 몸통",
                            "close": c, "zone_lo": b["open"], "zone_hi": b["close"], "stop": b["low"],
                            "level": round(b["open"]),
                            "info": "%s.%s 저점 %s 이탈 (최저 %s) → 최근 캔들(%s.%s)이 몸통 %s~%s 안으로 재진입"
                                    % (dead_date[4:6], dead_date[6:], money(b["low"]), money(re["bottom"]),
                                       today[4:6], today[6:], money(b["open"]), money(b["close"])),
                            "ref_date": today, "date": today})
        else:
            hi_after = after_base_high(bars, b)                  # 기준봉 뒤 최고가 (설명용)
            info = "기준봉 상단 %s → 하단 %s" % (money(b["close"]), money(b["open"]))
            if hi_after and hi_after > b["close"]:
                info += " (그 뒤 최고 %s)" % money(hi_after)
            if bars[last]["low"] <= b["open"] and c >= b["low"]:   # 오늘 저가가 하단(시가)을 찍음
                out.append({"type": "basepull", "label": "일봉 기준봉 꼬리 눌림", "zone_name": "기준봉 하단",
                            "close": c, "zone_lo": b["low"], "zone_hi": b["open"], "stop": b["low"],
                            "level": round(b["open"]),
                            "info": info + " · 오늘 저가 %s 로 하단 터치" % money(bars[last]["low"]),
                            "ref_date": b["date"], "date": today})
            elif b["open"] <= c <= b["close"]:                   # 몸통 안 (하단까진 안 옴)
                out.append({"type": "base", "label": "일봉 기준봉 눌림", "zone_name": "기준봉 몸통",
                            "close": c, "zone_lo": b["open"], "zone_hi": b["close"], "stop": b["low"],
                            "level": round(b["open"]),
                            "info": "기준봉 몸통 %s~%s 안 (하단까지는 아직)" % (money(b["open"]), money(b["close"])),
                            "ref_date": b["date"], "date": today})

    # ── 주봉 / 월봉 기준봉 ──
    try:
        months = fetch_monthly(code, 60)
    except Exception:
        months = []
    for unit, word, src, R, t_body, t_tail in (
            ("주", "주봉", to_weekly(bars), WBASE_RULES, "wbase", "wbasetail"),
            ("달", "월봉", months, MBASE_RULES, "mbase", "mbasetail")):
        if not src:
            continue
        wb = find_period_base(src, R)
        if not wb:
            continue
        head = "%s +%.0f%% · 거래량 %.1f배 · 상단 %s → 하단 %s%s · 그 뒤 %d%s째" % (
            word, wb["change"], wb["vol_ratio"], money(wb["close"]), money(wb["open"]),
            (" (그 뒤 최고 %s)" % money(wb["up_high"])) if wb["up_high"] and wb["up_high"] > wb["close"] else "",
            wb["weeks"], "주" if unit == "주" else "달")
        if wb["state"] == "tail":
            out.append({"type": t_tail, "label": "%s 기준봉 꼬리 눌림" % word, "zone_name": "기준봉 하단",
                        "close": c, "zone_lo": wb["lo"], "zone_hi": wb["hi"], "stop": wb["low"],
                        "level": round(wb["open"]), "info": head + " · 하단 부근",
                        "ref_date": wb["date"], "date": today})
        else:
            out.append({"type": t_body, "label": "%s 기준봉 눌림" % word, "zone_name": "기준봉 몸통",
                        "close": c, "zone_lo": wb["open"], "zone_hi": wb["close"], "stop": wb["low"],
                        "level": round(wb["open"]), "info": head + " · 몸통 안 (하단까지는 아직)",
                        "ref_date": wb["date"], "date": today})

    # ── 전저점 다지기 ──
    bt = find_bottom(bars)
    if bt and bt["in_zone"]:
        out.append({"type": "bottom", "label": "전저점 다지기", "zone_name": "전저점 부근",
                    "close": c, "zone_lo": bt["lo"], "zone_hi": bt["hi"], "stop": bt["lo"],
                    "level": bt["level"], "ref_date": bt["date"], "date": today})
    prev = bars[last - 1]["close"]
    chg = round((c / prev - 1) * 100, 2) if prev else None   # 전일 종가 대비 등락률
    for x in out:                           # 모든 알림에 수급 정보·등락률 함께 싣기
        x["supply"] = supply
        x["chg"] = chg
    return out


def run_pullback_check():
    with LOCK:
        targets = list(WATCH["passed"])
    sent = set(json.loads(SENT_FILE.read_text(encoding="utf-8"))) if SENT_FILE.exists() else set()
    found = []

    def one(t):
        try:
            return t, check_signals(t["code"])
        except Exception:
            return t, []

    with ThreadPoolExecutor(WORKERS) as ex:
        for i, (t, r) in enumerate(ex.map(one, targets), 1):
            for f in r:
                found.append(dict(f, code=t["code"], name=t["name"],
                                  reasons=t["reasons"], pct=t.get("pct"), cap=t.get("cap")))
            if i % 20 == 0:
                _set(stage="눌림목 확인 중", progress="%d / %d 종목" % (i, len(targets)))
    new = []
    for f in found:
        prefix = {"base": "", "basepull": "P:", "wbase": "WB:", "wbasetail": "WT:",
                  "mbase": "MB:", "mbasetail": "MT:", "basereturn": "RE:",
                  "bottom": "L:"}.get(f["type"], f["type"] + ":")
        key = "%s%s:%s" % (prefix, f["code"], f["ref_date"])
        if key not in sent:
            sent.add(key)
            new.append(f)
    SENT_FILE.write_text(json.dumps(sorted(sent)), encoding="utf-8")
    with LOCK:
        WATCH["pullback"] = found
        WATCH["checked_at"] = datetime.now(KST).strftime("%m-%d %H:%M")
        for f in new:
            WATCH["alerts"].append(dict(f, id=WATCH["next_id"]))
            WATCH["next_id"] += 1
        WATCH["alerts"] = WATCH["alerts"][-200:]
        WATCH["stage"], WATCH["progress"] = "대기 중", ""


def market_open():
    n = datetime.now(KST)
    return n.weekday() < 5 and (9, 0) <= (n.hour, n.minute) <= (15, 40)


REFRESH = threading.Event()   # 화면의 '새로고침' 버튼을 누르면 켜짐 → 바로 다시 확인


def watcher():
    last_run, was_open = 0, False
    while True:
        is_open = market_open()
        asked = REFRESH.is_set()
        REFRESH.clear()
        due = (asked or last_run == 0 or (is_open and time.time() - last_run >= CHECK_EVERY)
               or (was_open and not is_open))           # 새로고침 버튼, 처음 켰을 때, 장중 5분마다, 장 마감 직후 한 번
        if due:
            _set(stage="눌림목 확인 중", progress="새로고침 요청" if asked else "")
            threading.Thread(target=fill_trade_values, daemon=True).start()   # 거래대금 미리 받아두기
            try:
                screen_fundamentals()
                run_pullback_check()
            except Exception as e:
                _set(stage="오류", progress=str(e))
            last_run = time.time()
        was_open = is_open
        REFRESH.wait(30)                                # 30초 쉬다가, 새로고침을 누르면 바로 깨어남


def prepare_list():
    load_themes()
    try:
        print("종목 목록 %d개 준비 완료" % len(load_stock_list()))
    except Exception as e:
        print("종목 목록 준비 실패 (이름 검색과 눌림목 알림이 안 돼요):", e)
        _set(stage="오류", progress="종목 목록을 받지 못했습니다: %s" % e)
        return
    watcher()


if __name__ == "__main__":
    import threading
    import webbrowser
    from socketserver import ThreadingMixIn

    class Server(ThreadingMixIn, HTTPServer):
        daemon_threads = True

    try:
        server = Server(("127.0.0.1", PORT), Handler)   # 1) 서버부터 먼저 켭니다
    except OSError:
        print("[오류] %d번 포트가 이미 사용 중입니다." % PORT)
        print("       이전에 켜 둔 검은 창(서버)을 모두 닫고 run.bat 을 다시 실행해 주세요.")
        input("엔터를 누르면 창이 닫힙니다...")
        raise SystemExit
    print("=" * 56)
    print("  종목분석기  [%s]" % VERSION)
    print("=" * 56)
    print("종목분석기 실행 중 → http://localhost:%d  (끄려면 이 창을 닫으세요)" % PORT)
    threading.Thread(target=prepare_list, daemon=True).start()  # 2) 종목 목록은 뒤에서 준비
    webbrowser.open("http://localhost:%d" % PORT)                # 3) 서버가 켜진 뒤 브라우저 열기
    server.serve_forever()
