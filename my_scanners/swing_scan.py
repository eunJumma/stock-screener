# -*- coding: utf-8 -*-
"""
스윙존 스캐너 (swing_scan.py)

[지표 공식] 포카라 글의 차트 20종목 숫자로 역산해 20종목 모두 일치 확인함
  스윙존      = (최근 120거래일 최고가 + 최근 120거래일 최저가) / 2
  하늘색 선   = 스윙존 x 1.30   (차트 범례 '스윙존+30%')
  +7% 익절    = 스윙존 x 1.09
  +2%         = 스윙존 x 1.02 (분홍 띠 위쪽 끝)
  -10%        = 스윙존 x 0.90 (분홍 띠 아래쪽 끝)
  2차타점     = 스윙존 x 0.80 (분홍 점선)
  (주성·심텍·하나마이크론 차트의 빨간 동그라미가 +2%, -10% 자리에 있음)

[스캔 조건]
  최근 TOUCH_DAYS 거래일 안에 고가가 그날의 하늘색 선 이상이었던 종목
"""
import os, sys, json, time, datetime, webbrowser, warnings
from concurrent.futures import ThreadPoolExecutor
warnings.filterwarnings("ignore")

try:
    import FinanceDataReader as fdr
    import pandas as pd
except ImportError:
    print("필요한 프로그램을 설치합니다. 잠시만 기다리세요...")
    os.system(f'"{sys.executable}" -m pip install finance-datareader pandas')
    import FinanceDataReader as fdr
    import pandas as pd

# ===== 설정 (여기 숫자만 바꾸면 됩니다) =====
MIN_MARCAP_EOK = 3000   # 스캔 결과에 넣을 최소 시가총액 (억원)
SEARCH_MIN_MARCAP_EOK = 2000  # 검색창으로 찾을 수 있는 종목의 최소 시가총액 (억원, 0이면 전 종목·실행 시간 늘어남)
TOUCH_DAYS     = 40     # 최근 몇 거래일 안에 하늘색 선을 터치했는지 (40일 ≈ 2개월)
SWING_N        = 120    # 스윙존 계산 기간 (차트와 일치한 값: 120)
CHART_DAYS     = 200    # 클릭 시 보여줄 차트 길이 (거래일)
NEAR_PCT       = 3      # 돌파 임박: 종가가 타점 아래 몇 % 이내인지
RECROSS_DAYS   = 3      # 재돌파: 최근 몇 거래일 안에 종가가 타점 위로 올라섰는지
TREND_DAYS     = 10     # 주가↓ 스윙존↑: 몇 거래일 전과 비교할지
MAX_FAIL_PCT   = 30     # 주가 받기에 이 % 넘게 실패하면 결과 파일을 덮어쓰지 않음 (예전 결과 유지)
# ============================================

def calc(df):
    hh = df["High"].rolling(SWING_N).max()
    ll = df["Low"].rolling(SWING_N).min()
    z = (hh + ll) / 2
    return z

LEVELS = [(1.02, "+2%"), (0.90, "-10%"), (0.80, "2차타점")]

def find_circles(df, z):
    """하늘색 선 터치 후, 저가가 처음 +2% / -10% / 2차타점에 닿은 날 = 빨간 동그라미.
       아직 안 닿은 다음 가격(+2% 또는 -10%) = 회색 동그라미.
       새로 하늘색 선을 터치하면 처음부터 다시 셈."""
    sky = z * 1.3
    armed, hit, out = False, set(), []
    for i in range(len(df)):
        zi = z.iloc[i]
        if pd.isna(zi):
            continue
        if df["High"].iloc[i] >= sky.iloc[i]:
            armed, hit = True, set()
            continue
        if not armed:
            continue
        for m, name in LEVELS:
            if name not in hit and df["Low"].iloc[i] <= zi * m:
                hit.add(name)
                out.append((i, name, round(float(zi * m))))
    nxt = None
    if armed:
        for m, name in LEVELS[:2]:
            if name not in hit:
                nxt = (name, round(float(z.iloc[-1] * m)))
                break
    return out, nxt

def find_rebreak(after, za):
    """마지막 하늘색 터치 이후: 종가가 타점 아래로 이탈했다가 다시 타점에 다가오거나 넘어선 경우"""
    best = None
    if len(after) < 2:
        return None
    for m, name in LEVELS:
        lv = za * m
        below = after["Close"] < lv
        if not below.any():
            continue                                   # 이탈한 적 없음
        first = below.idxmax()                         # 처음 이탈한 날
        seg = after.loc[first:]
        lvs = lv.loc[first:]
        c, L = float(seg["Close"].iloc[-1]), float(lvs.iloc[-1])
        low_after = float(seg["Close"].min())
        gap = (c / L - 1) * 100
        kind = None
        if c >= L:
            # 최근 RECROSS_DAYS일 안에 아래 -> 위로 올라선 날이 있는지
            tail = (seg["Close"] < lvs).iloc[-(RECROSS_DAYS + 1):]
            if tail.iloc[:-1].any():
                kind = "재돌파"
        elif gap >= -NEAR_PCT and c > low_after:
            kind = "돌파 임박"
        if kind:
            cand = {"rb_kind": kind, "rb_level": name, "rb_price": round(L),
                    "rb_gap": round(gap, 1), "rb_date": first.strftime("%Y-%m-%d"),
                    "rb_low": round(low_after)}
            if best is None or abs(gap) < abs(best["rb_gap"]):
                best = cand
    return best

def live_base(df, after, za):
    """실시간 재계산용 기준값: '오늘 진행 중인 봉'을 뺀 어제까지의 종가로
       타점별 이탈 여부·이탈 후 최저 종가·최근 3일 이탈 여부를 저장"""
    today = datetime.date.today()
    has_today = df.index[-1].date() == today
    a = after.iloc[:-1] if (has_today and len(after) and after.index[-1].date() == today) else after
    zb = za.loc[a.index]
    out = {}
    for m, name in LEVELS:
        if len(a) == 0:
            out[name] = {"broke": False, "low": None, "prev": []}
            continue
        lv = zb * m
        below = a["Close"] < lv
        if not below.any():
            out[name] = {"broke": False, "low": None, "prev": []}
            continue
        first = below.idxmax()
        seg = a.loc[first:]
        out[name] = {"broke": True, "low": float(seg["Close"].min()),
                     "prev": [bool(v) for v in (seg["Close"] < lv.loc[first:]).iloc[-RECROSS_DAYS:]],
                     "first": first.strftime("%Y-%m-%d")}
    return out, has_today

def trend_of(df, z):
    """TREND_DAYS 거래일 전 종가·스윙존과 비교한 변화(%), 그 사이 스윙존이 오른 날/내린 날 수"""
    i0 = len(df) - 1 - TREND_DAYS          # 마지막 봉 기준 TREND_DAYS 거래일 전
    if i0 < 0 or pd.isna(z.iloc[i0]):
        return {"close_n": None, "z_n": None, "pchg_n": None, "zchg_n": None, "z_up_days": 0, "z_dn_days": 0}
    cn, zn = float(df["Close"].iloc[i0]), float(z.iloc[i0])
    zz, c = float(z.iloc[-1]), float(df["Close"].iloc[-1])
    zd = z.iloc[i0:].diff().dropna()
    return {"close_n": cn, "z_n": round(zn), "pchg_n": round((c / cn - 1) * 100, 1),
            "zchg_n": round((zz / zn - 1) * 100, 1), "z_up_days": int((zd > 0).sum()),
            "z_dn_days": int((zd < 0).sum())}

def quote_of(code, df):
    """현재가·등락률·거래대금: 네이버 값 우선, 없으면 가격 데이터로 계산(거래대금은 종가x거래량 추정)"""
    q = NAVER_QUOTE.get(code)
    if q:
        return {"price": q["price"], "chg": q["chg"], "tv": q["tv"], "tv_est": False}
    c = float(df["Close"].iloc[-1]); p = float(df["Close"].iloc[-2]) if len(df) > 1 else c
    return {"price": int(c), "chg": round((c / p - 1) * 100, 2),
            "tv": round(c * float(df["Volume"].iloc[-1]) / 1e8), "tv_est": True}

FAILS = {}        # 종목코드 -> (종목명, 오류 내용)  주가를 못 받은 종목
CALC_ERRS = {}    # 종목코드 -> (종목명, 오류 내용)  주가는 받았는데 계산 중 오류

def get_prices(code, start, tries=3):
    """주가 받기 (네이버). 실패하면 잠깐 쉬었다가 다시 시도"""
    last = None
    for i in range(tries):
        try:
            df = fdr.DataReader(code, start)
            if df is not None and len(df):
                return df
            last = ValueError("받은 주가가 비어 있음")
        except Exception as e:
            last = e
        time.sleep(1.5 * (i + 1))
    raise last

def scan_one(row, start):
    code, name = row["Code"], row["Name"]
    try:
        df = get_prices(code, start)
    except Exception as e:
        FAILS[code] = (name, f"{type(e).__name__}: {str(e)[:150]}")
        return None
    FAILS.pop(code, None)
    try:
        df = df[df["Volume"] > 0]
        if len(df) == 0:
            return None
        # 시총이 비어 오는 날: 주식 수 x 최근 종가로 직접 계산
        mc = row.get("Marcap")
        if mc is None or pd.isna(mc) or mc <= 0:
            mc = float(row["Stocks"]) * float(df["Close"].iloc[-1])
            row = dict(row, Marcap=mc)
        if mc < min(MIN_MARCAP_EOK, SEARCH_MIN_MARCAP_EOK) * 1e8:
            return None
        if len(df) < SWING_N + 5:
            return None
        z = calc(df)
        sky = z * 1.3
        recent = df.iloc[-TOUCH_DAYS:]
        touched = recent[recent["High"] >= sky.iloc[-TOUCH_DAYS:]]
        hit = (not touched.empty) and row["Marcap"] >= MIN_MARCAP_EOK * 1e8
        all_touch = df[df["High"] >= sky]
        last_touch_day = touched.index[-1] if not touched.empty else (all_touch.index[-1] if len(all_touch) else None)
        close = float(df["Close"].iloc[-1])
        zz = float(z.iloc[-1])
        peak = float(df["High"].loc[touched.index[0]:].max()) if not touched.empty else None
        pos = close / zz
        # 현재가 위치
        if pos >= 1.09:   status = "+7% 익절 위"
        elif pos >= 1.02: status = "+2% 위"
        elif pos >= 0.90: status = "+2% ~ -10% 사이"
        elif pos >= 0.80: status = "-10% ~ 2차타점 사이"
        else:             status = "2차타점 아래"
        # 마지막 하늘색 터치 이후, 저가가 그날의 매수가까지 내려온 적이 있는지
        after = df.loc[last_touch_day:].iloc[1:] if last_touch_day is not None else df.iloc[0:0]
        za = z.loc[after.index]
        stage = "미도달" if last_touch_day is not None else "-"
        if len(after):
            if (after["Low"] <= za * 0.80).any():   stage = "2차타점 도달"
            elif (after["Low"] <= za * 0.90).any(): stage = "-10% 도달"
            elif (after["Low"] <= za * 1.02).any(): stage = "+2% 도달"
        rb = find_rebreak(after, za) or {"rb_kind": "-", "rb_level": "-", "rb_price": None,
                                         "rb_gap": None, "rb_date": "-", "rb_low": None}
        b1, b2, b3 = zz * 1.02, zz * 0.90, zz * 0.80
        lb, has_today = live_base(df, after, za)
        circles, nxt = find_circles(df, z)
        off = len(df) - min(CHART_DAYS, len(df))
        c = df.iloc[-CHART_DAYS:]
        zc = z.iloc[-CHART_DAYS:]
        chart = {
            "d": [i.strftime("%m/%d") for i in c.index],
            "o": c["Open"].astype(int).tolist(), "h": c["High"].astype(int).tolist(),
            "l": c["Low"].astype(int).tolist(),  "c": c["Close"].astype(int).tolist(),
            "z": [None if pd.isna(v) else round(float(v), 1) for v in zc],
            "red": [[i - off, p, n] for i, n, p in circles if i >= off],
            "gray": list(nxt) if nxt else None,
        }
        return {
            "code": code, "name": name, "market": row["Market"],
            "marcap": round(row["Marcap"] / 1e8),
            "close": int(close), "swing": round(zz), "sky": round(zz * 1.3),
            **quote_of(code, df),
            "tp": round(zz * 1.09), "b1": round(b1), "b2": round(b2), "b3": round(b3),
            "g1": round((b1 / close - 1) * 100, 1), "g2": round((b2 / close - 1) * 100, 1),
            "pos": round(pos, 3), "status": status, "stage": stage,
            "next": f"{nxt[0]} {nxt[1]:,}" if nxt else "-",
            **rb,
            "hit": bool(hit),
            "touch_n": int(len(touched)),
            "last_touch": last_touch_day.strftime("%Y-%m-%d") if last_touch_day is not None else "-",
            "from_peak": round((close / peak - 1) * 100, 1) if peak else None,
            "chart": chart,
            "lb": lb, "has_today": has_today,
            **trend_of(df, z),
        }
    except Exception as e:
        CALC_ERRS[code] = (name, f"{type(e).__name__}: {str(e)[:150]}")
        return None

NAVER_QUOTE = {}   # 네이버에서 받은 현재가·등락률·거래대금

def naver_marcap(min_eok):
    """네이버 증권 시가총액 순위(stock.naver.com 시총 순위와 같은 데이터)를 큰 순서로 받음.
       min_eok(억원) 아래로 내려가면 멈춤. 결과: {종목코드: 시총(억원)}"""
    import requests
    out = {}
    for mk in ["KOSPI", "KOSDAQ"]:
        for p in range(1, 60):
            j = requests.get(f"https://m.stock.naver.com/api/stocks/marketValue/{mk}",
                             params={"page": p, "pageSize": 100},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=15).json()
            st = j.get("stocks", [])
            if not st:
                break
            for x in st:
                out[x["itemCode"]] = int(x["marketValue"].replace(",", ""))
                try:
                    NAVER_QUOTE[x["itemCode"]] = {
                        "price": int(x["closePrice"].replace(",", "")),
                        "chg": float(x["fluctuationsRatio"]),
                        "tv": round(int(x["accumulatedTradingValue"].replace(",", "")) / 100),  # 백만원 -> 억원
                    }
                except Exception:
                    pass
            if int(st[-1]["marketValue"].replace(",", "")) < min_eok:
                break
    return out

def main():
    print("종목 목록을 받는 중...")
    L = fdr.StockListing("KRX")
    L = L[L["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])]
    L = L[L["Code"].str.endswith("0")]                       # 우선주 제외
    L = L[~L["Name"].str.contains("스팩|리츠|ETN", na=False)]  # 스팩·리츠 제외
    L["Marcap"] = pd.to_numeric(L["Marcap"], errors="coerce")
    cap_min = min(MIN_MARCAP_EOK, SEARCH_MIN_MARCAP_EOK) * 1e8
    try:
        print("네이버 시가총액 순위를 받는 중...")
        nv = naver_marcap(cap_min / 1e8)
        if len(nv) > 100:
            L["Marcap"] = L["Code"].map(nv) * 1e8   # 네이버 순위에 없는 종목 = 기준 미만
            L = L[L["Marcap"].notna()]
            print(f"  네이버 시총 {len(nv)}종목 받음")
    except Exception as e:
        print("  네이버 시총을 못 받음 → 다른 방식 사용:", e)
    cache = os.path.join(os.path.dirname(os.path.abspath(__file__)), "listing_cache.csv")
    if L["Marcap"].notna().sum() > len(L) * 0.5:
        L[["Code", "Marcap"]].to_csv(cache, index=False)        # 정상인 날 시총 저장
        L = L[L["Marcap"] >= cap_min]
    else:
        print("※ 오늘 받은 종목 목록에 시가총액이 비어 있어서, 주식 수 x 최근 종가로 직접 계산합니다.")
        L = L[L["Stocks"].notna()]
        if os.path.exists(cache):                                # 저장된 시총으로 대상 미리 줄이기
            old = pd.read_csv(cache, dtype={"Code": str}).set_index("Code")["Marcap"]
            prev = L["Code"].map(old)
            L = L[prev.isna() | (prev >= cap_min * 0.6)]
    rows = L.to_dict("records")
    print(f"검사 대상 {len(rows)}종목 (시총 {min(MIN_MARCAP_EOK, SEARCH_MIN_MARCAP_EOK):,}억 이상)")

    start = (datetime.date.today() - datetime.timedelta(days=500)).isoformat()
    FAILS.clear(); CALC_ERRS.clear()
    out, done = [], 0
    with ThreadPoolExecutor(8) as ex:
        for r in ex.map(lambda x: scan_one(x, start), rows):
            done += 1
            if r: out.append(r)
            if done % 100 == 0:
                print(f"  {done}/{len(rows)} 검사, {sum(x['hit'] for x in out)}종목 발견"
                      + (f" · 주가 못 받음 {len(FAILS)}종목" if FAILS else ""))
    # 주가를 못 받은 종목은 잠깐 쉬었다가 천천히(2개씩) 한 번 더
    if FAILS:
        print(f"주가를 못 받은 {len(FAILS)}종목을 천천히 다시 받는 중...")
        time.sleep(5)
        again = [r for r in rows if r["Code"] in FAILS]
        with ThreadPoolExecutor(2) as ex:
            for r in ex.map(lambda x: scan_one(x, start), again):
                if r: out.append(r)
    if FAILS:
        print(f"※ 주가를 끝내 못 받은 종목 {len(FAILS)}개 (예: " + ", ".join(v[0] for v in list(FAILS.values())[:5]) + ")")
        for msg in sorted({v[1] for v in FAILS.values()})[:3]:
            print("   오류 내용:", msg)
    if CALC_ERRS:
        print(f"※ 계산 중 오류 {len(CALC_ERRS)}종목 (예: " + ", ".join(f"{v[0]} {v[1]}" for v in list(CALC_ERRS.values())[:3]) + ")")
    fail_pct = len(FAILS) / max(1, len(rows)) * 100
    base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base, "swing_scan.html")
    if fail_pct > MAX_FAIL_PCT and os.path.exists(path):
        msg = (f"주가 받기에 {len(FAILS)}/{len(rows)}종목({fail_pct:.0f}%) 실패 → 결과 파일을 바꾸지 않고 예전 결과를 그대로 둡니다. "
               "인터넷·네이버 연결을 확인하고 잠시 뒤 다시 스캔해 주세요.")
        print("!!", msg)
        raise RuntimeError(msg)
    out.sort(key=lambda x: -x["marcap"])
    print(f"완료: {sum(x['hit'] for x in out)}종목이 최근 {TOUCH_DAYS}거래일 안에 하늘색 선을 터치 (검색 가능 {len(out)}종목)")

    tpl = open(os.path.join(base, "swing_template.html"), encoding="utf-8").read()
    meta = {"date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "touch_days": TOUCH_DAYS, "min_cap": MIN_MARCAP_EOK, "n": SWING_N,
            "search_cap": SEARCH_MIN_MARCAP_EOK,
            "near_pct": NEAR_PCT, "trend_days": TREND_DAYS, "today": datetime.date.today().strftime("%m/%d")}
    html = tpl.replace("/*__DATA__*/", "const DATA=" + json.dumps(out, ensure_ascii=False)
                       + ";const META=" + json.dumps(meta, ensure_ascii=False) + ";")
    open(path, "w", encoding="utf-8").write(html)
    print("결과 파일:", path)
    if "--no-open" not in sys.argv:
        webbrowser.open("file:///" + path.replace("\\", "/"))

if __name__ == "__main__":
    try:
        main()
    except RuntimeError:
        pass          # 위에 이유를 이미 보여 줌
