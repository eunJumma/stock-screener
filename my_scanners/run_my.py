# -*- coding: utf-8 -*-
"""
은경 님 스캐너 4개를 GitHub에서 한 번에 돌려 결과를 data/my_*.json 으로 저장합니다.
판정은 원본 파일(server.py, candle_scan.py/html, ma_scan.py, swing_scan.py)의 함수를 그대로 불러 씁니다.

  python my_scanners/run_my.py            → 4개 모두
  python my_scanners/run_my.py ma candle  → 고른 것만 (analyzer, candle, ma, swing)

결과 파일 (화면·카톡이 읽음)
  data/my_analyzer.json   종목분석기 눌림목 알림 (실적·수급 통과 종목만)
  data/my_candle.json     반전 캔들: 기본값 판정 결과 + 화면에서 조건을 바꿔 볼 수 있게 일·주·월봉 자료
  data/my_ma.json         월봉 이평선 돌파
  data/my_swing.json      스윙존 (하늘색 선 터치)
"""
import importlib.util, json, os, sys, time, traceback
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "data")
KST = timezone(timedelta(hours=9))
sys.path.insert(0, HERE)


def now():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M")


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def save(fname, obj):
    os.makedirs(DATA, exist_ok=True)
    tmp = os.path.join(DATA, fname + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    for i in range(20):                       # PC 실시간판: 화면이 그 파일을 읽는 순간에는 윈도우가 바꾸기를 막아서 잠깐 기다렸다 다시
        try:
            os.replace(tmp, os.path.join(DATA, fname))
            break
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.3)
    print(f"  저장: data/{fname} ({os.path.getsize(os.path.join(DATA, fname)) / 1e6:.1f}MB)", flush=True)


# ───────────────────────── 1. 종목분석기 ─────────────────────────
def run_analyzer():
    """server.py 의 screen_fundamentals → check_signals 를 그대로 씀 (실적·수급 통과 종목만 검사)"""
    m = load("server")
    print(f"[종목분석기] {m.VERSION}", flush=True)
    m.load_stock_list()
    import threading
    done = threading.Event()

    def report():                             # GitHub 기록에 진행 상황을 1분마다 남김
        while not done.wait(60):
            print(f"  {m.WATCH['stage']} {m.WATCH['progress']}", flush=True)
    threading.Thread(target=report, daemon=True).start()
    try:
        m.screen_fundamentals()               # fundamentals.json 이 7일 안이면 그대로 씀
    finally:
        done.set()
    passed = list(m.WATCH["passed"])
    print(f"  실적 통과 {len(passed)}종목 → 눌림목 확인", flush=True)
    found, fail = [], []
    from concurrent.futures import ThreadPoolExecutor

    def one(t):
        try:
            return t, m.check_signals(t["code"]), None
        except Exception as e:
            return t, [], str(e)
    with ThreadPoolExecutor(m.WORKERS) as ex:
        for t, sigs, err in ex.map(one, passed):
            if err:
                fail.append({"code": t["code"], "name": t["name"], "error": err})
            for s in sigs:
                found.append(dict(s, code=t["code"], name=t["name"], reasons=t["reasons"],
                                  pct=t.get("pct"), cap=t.get("cap")))
    if passed and len(fail) > len(passed) * 0.3:
        raise RuntimeError(f"종목분석기: {len(fail)}/{len(passed)}종목 확인 실패 — 결과를 바꾸지 않음")
    by = {}
    for a in found:                                     # 화면·카톡용: 종목 하나에 알림 여러 개를 묶음
        x = by.setdefault(a["code"], {"ticker": a["code"], "name": a["name"], "price": a["close"],
                                      "change_rate": a.get("chg"), "market_cap": a.get("cap"),
                                      "reasons": a["reasons"], "pct": a.get("pct"), "supply": a.get("supply"),
                                      "signals": []})
        x["signals"].append({k: a.get(k) for k in ("type", "label", "zone_name", "zone_lo", "zone_hi",
                                                   "stop", "level", "info", "ref_date")})
    rows = sorted(by.values(), key=lambda x: (-len(x["signals"]), -(x["market_cap"] or 0)))
    save("my_analyzer.json", {"meta": {"lastUpdated": now(), "totalCount": len(rows), "version": m.VERSION,
                                       "fund_date": m.WATCH["fund_date"], "fund_total": m.WATCH["fund_total"],
                                       "passed": len(passed), "errors": len(fail),
                                       "rules": {"growth": m.GROWTH_RULES, "min_cap": m.MIN_MARKET_CAP,
                                                 "supply": m.SUPPLY_RULES, "stock": m.STOCK_RULES}},
                              "data": rows})
    print(f"  알림 {len(found)}건 ({len({a['code'] for a in found})}종목)", flush=True)


# ───────────────────────── 2. 반전 캔들 ─────────────────────────
# candle_scan.html 의 기본 설정값 (S = {...}) — 카톡 알림용 고정 조건
CANDLE_DEFAULT = {"tf": "주봉", "which": "now", "tol": 2, "look": 10, "drop": 15, "n": 300,
                  "near": 2, "up": 5, "near3": 2, "up3": 5, "near4": 2, "up4": 5, "ebig": 1, "fbig": 2,
                  "fvol": 0, "long": 1, "tail": 2, "otm": 0, "otp": 25, "otr": 33, "tw": 1, "gap": 0,
                  "ihup": 0, "ihin": 1, "rn": 5, "mc": 3000, "pats": [], "ma": 0, "man": 2}


def run_candle(m=None, refresh=False):
    """refresh=True (PC 실시간판, 두 번째부터): 원래 스캐너의 '새로고침'처럼 오늘 일봉만 새로 받아 마지막 캔들을 고침"""
    m = m or load("candle_scan")
    import candle_logic as L
    n = CANDLE_DEFAULT["n"]
    print(f"[반전 캔들] 거래대금 상위 {n}종목 일봉·주봉·월봉 {'새로고침' if refresh else '받는 중'}", flush=True)
    d = m.새로고침(n) if refresh else m.수집(n)
    stocks = d["종목"]
    err = [s for s in stocks if s.get("오류")]
    if len(err) > len(stocks) * 0.3:
        raise RuntimeError(f"반전 캔들: {len(err)}/{len(stocks)}종목 자료 못 받음 — 결과를 바꾸지 않음")
    hits = L.scan(stocks, CANDLE_DEFAULT)
    rows = [{"ticker": h["code"], "name": h["name"], "market": h["market"], "price": h["price"],
             "change_rate": h["chg"], "market_cap": h["cap"], "amount": round((h["amt"] or 0) / 100, 1),
             "themes": h["themes"], "match": h["match"]} for h in hits]
    save("my_candle.json", {"meta": {"lastUpdated": now(), "totalCount": len(rows), "collected": d["시각"],
                                     "settings": CANDLE_DEFAULT, "checked": len(stocks), "errors": len(err)},
                            "data": rows})
    # 조건을 바꿔 보는 화면(candle.html)용: 원래 스캐너 '데이터 받기' 결과와 같은 모양
    save("my_candle_bars.json", {"시각": d["시각"], "전체일반주": d["전체일반주"], "종목": stocks})
    print(f"  기본 조건(주봉·0봉 전·17패턴) 걸림 {len(hits)}종목", flush=True)


# ───────────────────────── 3. 월봉 이평선 돌파 ─────────────────────────
def run_ma():
    m = load("ma_scan")
    print(f"[월봉 이평 돌파] 시총 {m.MIN_MCAP}억 이상 · 거래대금 상위 {m.TOP_N}", flush=True)
    m.load_cache()
    m.scan(full=False)
    if m.state["error"] or not m.state["data"]:
        raise RuntimeError("월봉 이평 돌파 실패: " + (m.state["error"] or "결과 없음"))
    data = m.state["data"]
    if data["checked"] and len(data["errs"]) > data["checked"] * 0.3:
        raise RuntimeError(f"월봉 이평 돌파: {len(data['errs'])}/{data['checked']}종목 실패 — 결과를 바꾸지 않음")
    rows = [{"ticker": x["code"], "name": x["name"], "market": x["mk"], "price": x["price"],
             "change_rate": x["chg"], "market_cap": x["mcap"], "amount": round(x["tv"] / 100, 1),
             "rank": x["rank"], "months": x["months"], "used": x["used"], "ma": x["ma"],
             "below_prev": x["below_prev"], "is_new": x["is_new"], "gap": x["gap"]} for x in data["rows"]]
    rows.sort(key=lambda x: (not x["is_new"], x["rank"]))
    save("my_ma.json", {"meta": {"lastUpdated": now(), "totalCount": len(rows), "asof": data["asof"],
                                 "min_mcap": data["min_mcap"], "top_n": data["top_n"], "univ": data["univ"],
                                 "checked": data["checked"], "new_count": sum(r["is_new"] for r in rows),
                                 "short": data["short"], "errs": data["errs"]},
                        "data": rows})
    print(f"  모두 위 {len(data['rows'])}종목 (새로 올라선 {sum(r['is_new'] for r in data['rows'])})", flush=True)


# ───────────────────────── 4. 스윙존 ─────────────────────────
def run_swing():
    """swing_scan.py main() 과 같은 순서 (화면 파일 쓰기만 빼고 JSON 저장)"""
    m = load("swing_scan")
    import datetime as dt
    import pandas as pd
    fdr = m.fdr
    print("[스윙존] 종목 목록 받는 중", flush=True)
    try:
        L = fdr.StockListing("KRX")
    except Exception as e:
        # FinanceDataReader 의 KRX 목록은 '오늘 날짜' 저장 파일을 읽는데, 장중에는 그 파일이 아직 없어 404가 남
        # (2026-12-15 11시 확인) → 같은 조건의 목록을 네이버 시가총액 순위(주식만, ETF 제외)로 만듦
        print(f"  KRX 종목 목록을 못 받음({e}) → 네이버 시가총액 순위로 대신", flush=True)
        import requests
        recs = []
        for mk in ("KOSPI", "KOSDAQ"):
            for p in range(1, 80):
                st = requests.get(f"https://m.stock.naver.com/api/stocks/marketValue/{mk}",
                                  params={"page": p, "pageSize": 100}, headers={"User-Agent": "Mozilla/5.0"},
                                  timeout=15).json().get("stocks") or []
                for x in st:
                    if x.get("stockEndType") == "stock":
                        recs.append({"Code": x["itemCode"], "Name": x["stockName"], "Market": mk,
                                     "Marcap": float(str(x["marketValue"]).replace(",", "")) * 1e8, "Stocks": 1})
                if len(st) < 100:
                    break
        L = pd.DataFrame(recs)
    L = L[L["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])]
    L = L[L["Code"].str.endswith("0")]
    L = L[~L["Name"].str.contains("스팩|리츠|ETN", na=False)]
    L["Marcap"] = pd.to_numeric(L["Marcap"], errors="coerce")
    cap_min = min(m.MIN_MARCAP_EOK, m.SEARCH_MIN_MARCAP_EOK) * 1e8
    try:
        nv = m.naver_marcap(cap_min / 1e8)
        if len(nv) > 100:
            L["Marcap"] = L["Code"].map(nv) * 1e8
            L = L[L["Marcap"].notna()]
    except Exception as e:
        print("  네이버 시총을 못 받음 → 다른 방식 사용:", e)
    if L["Marcap"].notna().sum() > len(L) * 0.5:
        L = L[L["Marcap"] >= cap_min]
    else:
        L = L[L["Stocks"].notna()]
    rows = L.to_dict("records")
    print(f"  검사 대상 {len(rows)}종목", flush=True)
    start = (dt.date.today() - dt.timedelta(days=500)).isoformat()
    m.FAILS.clear(); m.CALC_ERRS.clear()
    out = []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        for r in ex.map(lambda x: m.scan_one(x, start), rows):
            if r:
                out.append(r)
    if m.FAILS:
        time.sleep(5)
        again = [r for r in rows if r["Code"] in m.FAILS]
        with ThreadPoolExecutor(2) as ex:
            for r in ex.map(lambda x: m.scan_one(x, start), again):
                if r:
                    out.append(r)
    fail_pct = len(m.FAILS) / max(1, len(rows)) * 100
    if fail_pct > m.MAX_FAIL_PCT:
        raise RuntimeError(f"스윙존: 주가 받기 {len(m.FAILS)}/{len(rows)}종목 실패 — 결과를 바꾸지 않음")
    out.sort(key=lambda x: -x["marcap"])
    meta = {"date": now(), "touch_days": m.TOUCH_DAYS, "min_cap": m.MIN_MARCAP_EOK, "n": m.SWING_N,
            "search_cap": m.SEARCH_MIN_MARCAP_EOK, "near_pct": m.NEAR_PCT, "trend_days": m.TREND_DAYS,
            "fails": len(m.FAILS)}
    keep = ("swing", "sky", "tp", "b1", "b2", "b3", "g1", "g2", "pos", "status", "stage", "next", "rb_kind",
            "rb_level", "rb_price", "rb_gap", "rb_date", "touch_n", "last_touch", "from_peak", "tv")
    rows = [dict({"ticker": x["code"], "name": x["name"], "market": x["market"], "price": x["price"],
                  "change_rate": x["chg"], "market_cap": x["marcap"]}, **{k: x.get(k) for k in keep})
            for x in out if x["hit"]]
    save("my_swing.json", {"meta": dict(meta, lastUpdated=now(), totalCount=len(rows), searchable=len(out)),
                           "data": rows})
    print(f"  하늘색 선 터치 {sum(x['hit'] for x in out)}종목 (검색 가능 {len(out)})", flush=True)


# ───────────────────────── 5. 수급 (정렬용) ─────────────────────────
def run_flow():
    """내 스캐너 결과 종목 + 반전 캔들 300종목의 최근 5·10·20거래일 외국인·기관 순매수금액 합계.
    ma_scan.py 의 flow_sum 을 그대로 씀 (= 그날 순매수 수량 × 그날 종가, 추정치)"""
    m = load("ma_scan")
    codes = set()
    for f in ("my_analyzer.json", "my_candle.json", "my_ma.json", "my_swing.json"):
        try:
            with open(os.path.join(DATA, f), encoding="utf-8") as fp:
                codes |= {r["ticker"] for r in json.load(fp).get("data") or []}
        except Exception:
            pass
    try:
        with open(os.path.join(DATA, "my_candle_bars.json"), encoding="utf-8") as fp:
            codes |= {s["코드"] for s in json.load(fp).get("종목") or [] if not s.get("오류")}
    except Exception:
        pass
    print(f"[수급] {len(codes)}종목 외국인·기관 순매수 받는 중", flush=True)
    out, fail = {}, []
    from concurrent.futures import ThreadPoolExecutor

    def one(c):
        try:
            return c, m.flow_sum(c), None
        except Exception as e:
            return c, None, str(e)
    with ThreadPoolExecutor(6) as ex:
        for c, d, e in ex.map(one, sorted(codes)):
            if d:
                out[c] = d
            else:
                fail.append(c)
    if codes and len(fail) > len(codes) * 0.3:
        raise RuntimeError(f"수급: {len(fail)}/{len(codes)}종목 실패 — 결과를 바꾸지 않음")
    # 거래대금 (정렬용): 네이버 시가총액 목록의 그날 누적 거래대금 — 코스피·코스닥 전 종목
    try:
        amt = {}
        for mk in ("KOSPI", "KOSDAQ"):
            for page in range(1, 80):
                d = m.get(f"https://m.stock.naver.com/api/stocks/marketValue/{mk}?page={page}&pageSize=100").json()
                st = d.get("stocks") or []
                for x in st:
                    amt[x["itemCode"]] = round(m.num(x.get("accumulatedTradingValue")) / 100, 1)   # 백만원 → 억원
                if len(st) < 100:
                    break
        if len(amt) < 1000:
            raise RuntimeError(f"거래대금 목록이 너무 적음 ({len(amt)})")
        save("my_amount.json", {"meta": {"lastUpdated": now(), "unit": "억원", "count": len(amt)}, "data": amt})
    except Exception as e:
        print(f"::warning::거래대금 목록 실패 — 예전 것 유지: {e}", flush=True)
    save("my_flow.json", {"meta": {"lastUpdated": now(), "count": len(out), "fails": len(fail),
                                   "note": "원, 추정치 = 그날 순매수 수량 × 그날 종가. f=외국인 o=기관 d=실제 더한 날 수"},
                          "data": out})
    print(f"  수급 {len(out)}종목 (실패 {len(fail)})", flush=True)


# ───────────────────────── 6. 차트 자료 (종목 창의 3분할·일봉·주봉·월봉) ─────────────────────────
BARS_DIR = os.path.join(DATA, "bars")


def chart_tickers():
    """화면에 나오는 모든 종목: data/*.json 의 data 목록에 있는 종목코드 전부"""
    out = set()
    for f in os.listdir(DATA):
        if not f.endswith(".json") or f in ("chart_data.json", "my_candle_bars.json", "my_flow.json"):
            continue
        try:
            with open(os.path.join(DATA, f), encoding="utf-8") as fp:
                d = json.load(fp)
        except Exception:
            continue
        rows = d.get("data") if isinstance(d, dict) else None
        if isinstance(rows, list):
            for r in rows:
                t = r.get("ticker") if isinstance(r, dict) else None
                if isinstance(t, str) and len(t) == 6:
                    out.add(t)
    return out


def run_bars(missing_only=False):
    """server.py(종목분석기)의 chart_bars 를 그대로 씀 — 📊 펀더멘탈과 같은 출처·개수
    (일봉 800개·주봉 525개 = 네이버 fchart / 월봉 = api.stock.naver.com 1990년부터)"""
    m = load("server")
    os.makedirs(BARS_DIR, exist_ok=True)
    codes = sorted(chart_tickers())
    if missing_only:
        codes = [c for c in codes if not os.path.exists(os.path.join(BARS_DIR, c + ".json"))]
    print(f"[차트 자료] {len(codes)}종목 일봉·주봉·월봉 받는 중", flush=True)
    num = lambda v: int(v) if float(v).is_integer() else round(v, 2)

    def one(c):
        try:
            d = {}
            for tf, k in (("day", "d"), ("week", "w"), ("month", "m")):
                d[k] = [[r[0].replace("-", "")] + [num(x) for x in r[1:6]] for r in m.chart_bars(c, tf)]
            if not d["d"]:
                return c, "일봉 없음"
            with open(os.path.join(BARS_DIR, c + ".json"), "w", encoding="utf-8") as fp:
                json.dump(d, fp, separators=(",", ":"))
            return c, None
        except Exception as e:
            return c, str(e)
    from concurrent.futures import ThreadPoolExecutor
    fail, t0 = [], time.time()
    with ThreadPoolExecutor(8) as ex:
        for i, (c, err) in enumerate(ex.map(one, codes), 1):
            if err:
                fail.append(c)
            if i % 200 == 0:
                print(f"  {i}/{len(codes)} ({time.time() - t0:.0f}초)", flush=True)
    print(f"  차트 자료 {len(codes) - len(fail)}종목 저장 (실패 {len(fail)})", flush=True)
    if codes and len(fail) > len(codes) * 0.3:
        raise RuntimeError(f"차트 자료: {len(fail)}/{len(codes)}종목 실패")


JOBS = {"analyzer": run_analyzer, "candle": run_candle, "ma": run_ma, "swing": run_swing, "flow": run_flow,
        "bars": run_bars}
DEFAULT = ["analyzer", "candle", "ma", "swing", "flow"]      # bars 는 1번 스크리너가 끝난 뒤 따로 실행

if __name__ == "__main__":
    pick = [a for a in sys.argv[1:] if a in JOBS] or DEFAULT
    if "--missing" in sys.argv and pick == ["bars"]:
        JOBS["bars"] = lambda: run_bars(missing_only=True)
    bad = []
    for k in pick:
        t = time.time()
        try:
            JOBS[k]()
            print(f"  ({k} {time.time() - t:.0f}초)\n", flush=True)
        except Exception as e:
            traceback.print_exc()
            print(f"::warning::{k} 실패 — 예전 결과를 그대로 둡니다: {e}", flush=True)
            bad.append(k)
    if len(bad) == len(pick):
        sys.exit(1)
