# -*- coding: utf-8 -*-
"""
월봉 이평선 돌파 스캐너 (ma_scan.py) - 실시간 새로고침 버전

조건
  - 시가총액 MIN_MCAP 억 이상 보통주(우선주·ETF·ETN·스팩 제외)
  - 그중 거래대금 상위 TOP_N 종목
  - 현재가가 월봉 이평선을 모두 넘음. 상장 기간에 따라 보는 이평선:
      120개월 이상 : 5·10·20·60·80·120
      80~119개월   : 5·10·20·60·80
      60~79개월    : 5·10·20·60
      40~59개월    : 5·10·20·40
      20~39개월    : 5·10·20
      20개월 미만  : 제외
  - '새로 올라선 종목' = 지난달 종가로는 하나 이상 이평선 아래였던 종목

실행하면 내 PC에 작은 서버(http://localhost:8765)가 켜지고 대시보드가 열립니다.
이 창을 닫으면 서버도 꺼집니다.
필요한 것: 파이썬 3, requests  (설치: pip install requests)
"""
import json, os, re, socket, sys, time, threading, webbrowser
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

try:
    import requests
except ImportError:
    print("requests 가 없습니다. 명령창에서  pip install requests  를 먼저 실행하세요.")
    input("엔터를 누르면 종료합니다."); sys.exit(1)

# ===== 설정 =====
MIN_MCAP = 2000      # 시가총액 하한 (억원)
TOP_N = 500          # 거래대금 순위 범위
PORT = 8765          # 시작 포트. 사용 중이면 8766, 8767… 순서로 빈 포트를 찾음
# ================

H = {"User-Agent": "Mozilla/5.0"}
BASE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(BASE, "ma_cache.json")   # 월봉 저장 파일 (자동 생성)
HTML_PATH = os.path.join(BASE, "ma_dashboard.html")

hist = {}            # 종목코드 -> {"keys": [YYYYMM...], "bars": [[시,고,저,종]...]}
hist_lock = threading.Lock()
state = {"running": False, "msg": "대기 중", "done": 0, "total": 0, "data": None, "error": ""}


def ma_set(n_months):
    """상장 개월 수에 따라 볼 이평선"""
    if n_months >= 120: return [5, 10, 20, 60, 80, 120]
    if n_months >= 80:  return [5, 10, 20, 60, 80]
    if n_months >= 60:  return [5, 10, 20, 60]
    if n_months >= 40:  return [5, 10, 20, 40]
    if n_months >= 20:  return [5, 10, 20]
    return None


def num(s):
    s = str(s).replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return 0.0


def get(url, timeout=15):
    for i in range(3):                      # 연결이 끊기면 2번 더 시도
        try:
            return requests.get(url, headers=H, timeout=timeout)
        except Exception:
            if i == 2:
                raise
            time.sleep(1.5)


def get_universe():
    """시총순 목록을 여러 페이지 동시에 받는다. 시총 하한 밑 페이지가 나오면 멈춘다."""
    def page(mk, p):
        url = f"https://m.stock.naver.com/api/stocks/marketValue/{mk}?page={p}&pageSize=100"
        return get(url).json().get("stocks", [])

    stocks = []
    with ThreadPoolExecutor(8) as ex:
        for mk in ["KOSPI", "KOSDAQ"]:
            p, stop = 1, False
            while not stop:
                batch = list(ex.map(lambda q: page(mk, q), range(p, p + 8)))
                for lst in batch:
                    if not lst:
                        stop = True; break
                    for s in lst:
                        s["_mk"] = "코스피" if mk == "KOSPI" else "코스닥"
                    stocks += lst
                    if num(lst[-1]["marketValue"]) < MIN_MCAP:
                        stop = True; break
                p += 8
    return stocks


def is_common(s):
    if s.get("stockEndType") != "stock":
        return False
    if s["itemCode"][-1] != "0":            # 우선주 코드
        return False
    name = s["stockName"]
    if re.search(r"(우|우B|우C|\(전환\))$", name) or "스팩" in name:
        return False
    return True


def fetch_monthly(code):
    """일봉 약 12년치로 월봉을 만든다 (네이버 월봉은 최대 120개라 지난달 120이평 계산이 안 됨)."""
    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count=3000&requestType=0"
    t = get(url, timeout=30).text
    bars = {}
    for r in re.findall(r'data="([^"]+)"', t):
        f = r.split("|")
        ym = f[0][:6]
        o, h, l, c = float(f[1]), float(f[2]), float(f[3]), float(f[4])
        if o == 0: o = c                    # 거래정지일 등
        if h == 0: h = c
        if l == 0: l = c
        if ym not in bars:
            bars[ym] = [o, h, l, c]
        else:
            b = bars[ym]
            b[1] = max(b[1], h); b[2] = min(b[2], l); b[3] = c
    keys = sorted(bars)
    return {"keys": keys, "bars": [bars[k] for k in keys]}


def load_cache():
    global hist
    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                c = json.load(f)
            if c.get("month") == datetime.now().strftime("%Y%m"):   # 달이 바뀌면 새로 받기
                hist = c["hist"]
                print(f"저장된 월봉 {len(hist)}종목 불러옴")
        except Exception:
            hist = {}


def save_cache():
    with hist_lock:
        c = {"month": datetime.now().strftime("%Y%m"), "hist": hist}
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(c, f)


def ma(cl, n):
    return sum(cl[-n:]) / n if len(cl) >= n else None


def evaluate(s, h):
    """현재가로 이번 달 월봉 종가를 바꿔서 조건 검사"""
    price = num(s["closePrice"])
    ym = (s.get("localTradedAt") or "")[:7].replace("-", "") or datetime.now().strftime("%Y%m")
    keys, bars = list(h["keys"]), [list(b) for b in h["bars"]]
    if keys and keys[-1] == ym:
        b = bars[-1]; b[3] = price; b[1] = max(b[1], price); b[2] = min(b[2], price)
    elif not keys or keys[-1] < ym:
        keys.append(ym); bars.append([price, price, price, price])
    cl = [b[3] for b in bars]
    used = ma_set(len(cl))
    if not used:
        return None, len(cl)
    now_ma = {n: ma(cl, n) for n in used}
    if not all(price > v for v in now_ma.values()):
        return None, len(cl)
    prev_cl = cl[:-1]
    used_prev = ma_set(len(prev_cl)) or []
    prev_ma = {n: ma(prev_cl, n) for n in used_prev}
    below_prev = [n for n, v in prev_ma.items() if prev_cl[-1] <= v]
    return {
        "price": price, "chg": num(s["fluctuationsRatio"]), "prevcl": prev_cl[-1],
        "months": len(cl), "used": used, "ma": {str(n): round(v, 2) for n, v in now_ma.items()},
        "below_prev": below_prev, "is_new": len(below_prev) > 0,
        "gap": round((price / max(now_ma.values()) - 1) * 100, 2),
    }, len(cl)


def scan(full=False):
    try:
        state.update(running=True, error="", done=0, total=0, msg="종목 목록·현재가 받는 중")
        if full:
            with hist_lock:
                hist.clear()
        allst = get_universe()
        univ = [s for s in allst if num(s["marketValue"]) >= MIN_MCAP and is_common(s)]
        univ.sort(key=lambda s: num(s["accumulatedTradingValue"]), reverse=True)
        top = univ[:TOP_N]

        need = [s["itemCode"] for s in top if s["itemCode"] not in hist]
        errs = []
        if need:
            state.update(msg=f"월봉 받는 중 ({len(need)}종목)", total=len(need))

            def job(code):
                try:
                    h = fetch_monthly(code)
                    with hist_lock:
                        hist[code] = h
                except Exception as e:
                    errs.append(code)
                state["done"] += 1
            with ThreadPoolExecutor(8) as ex:
                list(ex.map(job, need))
            save_cache()

        state.update(msg="계산 중")
        rows, short = [], []
        for i, s in enumerate(top, 1):
            h = hist.get(s["itemCode"])
            if not h:
                continue
            r, months = evaluate(s, h)
            if months < 20:
                short.append({"code": s["itemCode"], "name": s["stockName"], "months": months})
            if r:
                r.update(rank=i, code=s["itemCode"], name=s["stockName"], mk=s["_mk"],
                         mcap=num(s["marketValue"]), tv=num(s["accumulatedTradingValue"]))
                rows.append(r)
        name_of = {s["itemCode"]: s["stockName"] for s in top}
        state["data"] = {
            "asof": top[0].get("localTradedAt", "") if top else "",
            "made": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "min_mcap": MIN_MCAP, "top_n": TOP_N, "univ": len(univ), "checked": len(top),
            "rows": rows, "short": short, "errs": [{"code": c, "name": name_of.get(c, c)} for c in errs],
        }
        n_new = sum(r["is_new"] for r in rows)
        state["msg"] = f"완료 {state['data']['made']}"
        print(f"[{state['data']['made']}] 새로 올라선 {n_new}개 / 이미 모두 위 {len(rows) - n_new}개 / 오류 {len(errs)}개")
    except Exception as e:
        state.update(error=str(e), msg="오류")
        print("오류:", e)
    finally:
        state["running"] = False


chart_cache = {}     # 종목코드 -> (받은 시각, 일봉)


def daily_rows(code):
    """일봉 약 12년치 [날짜, 시, 고, 저, 종, 거래량]. 같은 종목은 30초 동안 재사용."""
    c = chart_cache.get(code)
    if c and time.time() - c[0] < 30:
        return c[1]
    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count=3000&requestType=0"
    t = get(url, timeout=30).text
    rows = []
    for r in re.findall(r'data="([^"]+)"', t):
        f = r.split("|")
        o, h, l, c_, v = float(f[1]), float(f[2]), float(f[3]), float(f[4]), float(f[5])
        rows.append([f[0], o or c_, h or c_, l or c_, c_, v])
    chart_cache[code] = (time.time(), rows)
    return rows


def group_bars(rows, tf):
    """일봉을 주봉(월요일 시작 주)·월봉으로 묶는다."""
    if tf == "day":
        return [[d[:4] + "-" + d[4:6] + "-" + d[6:]] + r[1:] for r in rows for d in [r[0]]]
    out, cur_key = [], None
    for r in rows:
        d = datetime.strptime(r[0], "%Y%m%d")
        if tf == "week":
            y, w, _ = d.isocalendar(); key = (y, w)
        else:
            key = (d.year, d.month)
        if key != cur_key:
            out.append([d.strftime("%Y-%m-%d") if tf == "week" else d.strftime("%Y-%m-01")] + r[1:])
            cur_key = key
        else:
            b = out[-1]
            b[2] = max(b[2], r[2]); b[3] = min(b[3], r[3]); b[4] = r[4]; b[5] += r[5]
    return out


def monthly_full(code):
    """차트용 월봉 전체 기간 [날짜, 시, 고, 저, 종, 거래량] (네이버 api.stock.naver.com).
    일봉 12년치로 만든 월봉은 200·240이평을 그릴 만큼 길지 않아서 차트에만 이걸 씀 (스캔 조건 계산은 그대로)."""
    end = datetime.now().strftime("%Y%m%d") + "2359"
    d = get(f"https://api.stock.naver.com/chart/domestic/item/{code}/month?startDateTime=199001010000&endDateTime={end}").json()
    out = []
    for x in d:
        c = float(x.get("closePrice") or 0)
        if c <= 0:
            continue
        o, h, l = (float(x.get(k) or 0) for k in ("openPrice", "highPrice", "lowPrice"))
        if o <= 0:
            o = h = l = c
        # 아주 옛날 자료 중 액면분할 반영이 안 된 달이 섞여 있음(삼성전자 1990년 초) → 한 달 새 10배 넘게 튀면 그 앞은 버림
        if out and not (0.1 < o / out[-1][4] < 10):
            out = []
        dt = x["localDate"]
        out.append([f"{dt[:4]}-{dt[4:6]}-{dt[6:]}", o, h, l, c, float(x.get("accumulatedTradingVolume") or 0)])
    return out


flow_cache = {}      # 종목코드 -> (받은 시각, 합계)


def flow_sum(code):
    """최근 5·10·20거래일 외국인·기관 순매수금액 합계 (원, 추정치 = 그날 순매수 수량 × 종가). 10분 동안 재사용."""
    c = flow_cache.get(code)
    if c and time.time() - c[0] < 600:
        return c[1]
    d = get(f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=25").json()
    rows = sorted(d, key=lambda x: x["bizdate"])
    out = {"end": rows[-1]["bizdate"] if rows else ""}
    for n in (5, 10, 20):
        t = rows[-n:]
        out[f"f{n}"] = sum(num(x["foreignerPureBuyQuant"]) * num(x["closePrice"]) for x in t)
        out[f"o{n}"] = sum(num(x["organPureBuyQuant"]) * num(x["closePrice"]) for x in t)
        out[f"d{n}"] = len(t)                 # 실제로 더한 날 수 (상장한 지 얼마 안 되면 n보다 적음)
    flow_cache[code] = (time.time(), out)
    return out


def start_scan(full=False):
    if state["running"]:
        return False
    state["running"] = True
    threading.Thread(target=scan, args=(full,), daemon=True).start()
    return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype="application/json; charset=utf-8", code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html", "/ma_dashboard.html"):
            with open(HTML_PATH, encoding="utf-8") as f:
                self.send(f.read(), "text/html; charset=utf-8")
        elif u.path == "/api/refresh":
            full = parse_qs(u.query).get("full", ["0"])[0] == "1"
            self.send(json.dumps({"started": start_scan(full)}))
        elif u.path == "/api/status":
            st = {k: state[k] for k in ("running", "msg", "done", "total", "error")}
            st["made"] = state["data"]["made"] if state["data"] else ""
            self.send(json.dumps(st, ensure_ascii=False))
        elif u.path == "/api/chart":
            q = parse_qs(u.query)
            code = q.get("code", [""])[0]; tf = q.get("tf", ["month"])[0]
            if not re.fullmatch(r"[0-9A-Z]{6}", code) or tf not in ("day", "week", "month"):
                self.send(json.dumps({"error": "잘못된 요청"}), code=400); return
            try:
                bars = None
                if tf == "month":
                    try:
                        bars = monthly_full(code)
                    except Exception:
                        bars = None          # 실패하면 일봉으로 만든 월봉(약 12년치)
                if not bars or len(bars) < 2:
                    bars = group_bars(daily_rows(code), tf)
                self.send(json.dumps({"bars": bars}))
            except Exception as e:
                self.send(json.dumps({"error": str(e)}, ensure_ascii=False), code=500)
        elif u.path == "/api/flowsum":
            codes = [c for c in parse_qs(u.query).get("codes", [""])[0].split(",") if re.fullmatch(r"[0-9A-Z]{6}", c)][:60]

            def one(code):
                try:
                    return code, flow_sum(code)
                except Exception as e:
                    return code, {"error": str(e)}
            with ThreadPoolExecutor(6) as ex:
                res = dict(ex.map(one, codes))
            self.send(json.dumps(res, ensure_ascii=False))
        elif u.path == "/api/data":
            self.send(json.dumps(state["data"], ensure_ascii=False))
        else:
            self.send("not found", "text/plain", 404)


class Server(ThreadingHTTPServer):
    # 윈도우에서 다른 프로그램이 쓰는 포트에 같이 붙지 않도록 '포트 공유'를 끄고 독점 사용
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def port_answering(port):
    """그 포트에서 이미 무언가 응답하면 True (IPv4·IPv6 둘 다 확인)"""
    for fam, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(fam, socket.SOCK_STREAM) as c:
                c.settimeout(0.3)
                if c.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            pass
    return False


def open_server():
    for port in range(PORT, PORT + 40):
        if port_answering(port):
            print(f"  {port}번 포트는 다른 프로그램이 사용 중 → 건너뜀")
            continue
        try:
            return Server(("127.0.0.1", port), Handler), port
        except OSError:
            print(f"  {port}번 포트 사용 불가 → 건너뜀")
    return None, None


def main():
    if not os.path.exists(HTML_PATH):
        print("ma_dashboard.html 이 같은 폴더에 없습니다."); input(); return
    srv, port = open_server()
    if not srv:
        print("빈 포트를 찾지 못했습니다."); input("엔터를 누르면 종료합니다."); return
    load_cache()
    start_scan()
    url = f"http://127.0.0.1:{port}"
    print(f"대시보드: {url}   (이 창을 닫으면 꺼집니다)")
    webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
