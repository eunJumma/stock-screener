# -*- coding: utf-8 -*-
"""
실시간판 — PC에서 '지금 시각' 기준으로 보는 화면 (실시간판.bat 으로 실행)

  1) GitHub 저장소에서 최신 프로그램 파일을 받음 (화면·스캐너를 고치면 자동으로 따라옴)
  2) GitHub 웹 화면이 받아 둔 자료(1번 스크리너 21개·차트·저장본)를 받음 — 처음 화면을 바로 띄우려고
  3) 내 스캐너 4개를 지금 시세로 다시 판정 — 장중(평일 08:55~15:45)에는 끝나면 바로 다시 반복
       월봉 이평 돌파 → 반전 캔들(두 번째부터 오늘 캔들만 고침) → 스윙존 → 종목분석기, 수급은 30분마다
  4) 브라우저로 http://127.0.0.1:9020/ 을 엶
       · 내 스캐너 화면의 현재가·등락률·거래대금은 10초마다 새로 받음 (📊 펀더멘탈과 같은 네이버 실시간 시세)
       · 종목 창 차트는 열 때 네이버에서 오늘 캔들까지 받음
       · 종목 창의 [📊 펀더멘탈] → pick_alert.py 와 같은 자료를 그 자리에서 받아 새 탭으로 엶

이 검은 창을 닫으면 멈춥니다.
"""
import io, json, os, re, subprocess, sys, threading, time, traceback, urllib.parse, urllib.request, webbrowser, zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
MY = os.path.join(ROOT, "my_scanners")
DATA = os.path.join(ROOT, "data")
KST = timezone(timedelta(hours=9))
REPO_ZIP = "https://github.com/eunJumma/stock-screener/archive/refs/heads/main.zip"
SITE = "https://eunjumma.github.io/stock-screener/"
PAGE = "주식_스크리너_전체.html"
PORT = 9020
LIVE_SEC = 10                 # 화면이 현재가를 새로 받는 간격(초)
MIN_CYCLE_SEC = 180           # 장중 스캐너 한 바퀴 최소 간격(초) — 빨리 끝나도 3분은 쉼
FLOW_EVERY_SEC = 1800         # 수급(외국인·기관)은 30분마다
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"}


def log(*a):
    print(f"[{datetime.now(KST):%H:%M:%S}]", *a, flush=True)


def http_get(url, timeout=60, headers=None):
    req = urllib.request.Request(url, headers=dict(UA, **(headers or {})))
    return urllib.request.urlopen(req, timeout=timeout)


# ───────────────────────── 0. 필요한 파이썬 부품 ─────────────────────────
def check_packages():
    need = {"requests": "requests", "pandas": "pandas", "FinanceDataReader": "finance-datareader"}
    miss = []
    for mod, pkg in need.items():
        try:
            __import__(mod)
        except ImportError:
            miss.append(pkg)
    if miss:
        log("필요한 부품 설치 중:", ", ".join(miss))
        subprocess.call([sys.executable, "-m", "pip", "install", "--quiet"] + miss)


# ───────────────────────── 1. 프로그램 파일 업데이트 ─────────────────────────
def self_update():
    if "--no-update" in sys.argv:
        return
    log("최신 프로그램 파일 확인 중 (GitHub)")
    try:
        z = zipfile.ZipFile(io.BytesIO(http_get(REPO_ZIP, 120).read()))
    except Exception as e:
        log("  업데이트 확인 못 함 — 지금 있는 파일로 실행합니다:", e)
        return
    changed = []
    for info in z.infolist():
        if info.is_dir() or "/" not in info.filename:
            continue
        rel = info.filename.split("/", 1)[1]
        # 자료는 2단계에서 따로 받음. 실행 중인 bat 파일은 덮어쓰면 윈도우가 헷갈려서 건드리지 않음
        if not rel or rel.startswith(("data/", ".github/")) or rel.lower().endswith(".bat"):
            continue
        dst = os.path.join(ROOT, *rel.split("/"))
        new = z.read(info)
        try:
            with open(dst, "rb") as f:
                if f.read() == new:
                    continue
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(new)
        changed.append(rel)
    log(f"  새로 받은 파일 {len(changed)}개" if changed else "  이미 최신")
    if "live_server.py" in changed:
        log("  실시간판 프로그램이 바뀌어서 새 프로그램으로 다시 시작합니다")
        sys.exit(subprocess.call([sys.executable, os.path.abspath(__file__), "--no-update"] + sys.argv[1:]))


# ───────────────────────── 2. GitHub 웹 화면 자료 받기 ─────────────────────────
def site_files():
    """화면(html)의 DATA_FILES 목록 + 재무·차트 자료 + 스캐너 저장본"""
    with open(os.path.join(ROOT, PAGE), encoding="utf-8") as f:
        html = f.read()
    block = html[html.index("const DATA_FILES"):]
    block = block[:block.index("};")]
    names = re.findall(r"'([\w]+\.json)'", block)
    out = [("data/" + n, os.path.join(DATA, n)) for n in names]
    out += [("data/financial_data.json", os.path.join(DATA, "financial_data.json")),
            ("data/chart_data.json", os.path.join(DATA, "chart_data.json")),
            ("data/my_candle_bars.json", os.path.join(DATA, "my_candle_bars.json"))]
    # 스캐너 저장본: 종목분석기 실적 검사(7일)·월봉 이평 월봉·종목 목록 — 없으면 처음 실행이 아주 오래 걸림
    for n in ("fundamentals.json", "ma_cache.json", "stocks_v3.json"):
        out.append(("cache/" + n, os.path.join(MY, n)))
    return out


def fetch_if_newer(rel, dst):
    """내 PC 파일보다 GitHub 것이 새것일 때만 받음 (PC가 방금 다시 판정한 결과를 옛 것으로 덮지 않게)"""
    h = {}
    if os.path.exists(dst):
        h["If-Modified-Since"] = formatdate(os.path.getmtime(dst), usegmt=True)
    try:
        r = http_get(SITE + rel, 180, h)
    except urllib.error.HTTPError as e:
        return "같음" if e.code == 304 else f"없음({e.code})"
    except Exception as e:
        return f"실패({e})"
    body = r.read()
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".down"
    with open(tmp, "wb") as f:
        f.write(body)
    for i in range(10):
        try:
            os.replace(tmp, dst)
            break
        except PermissionError:
            time.sleep(0.3)
    lm = r.headers.get("Last-Modified")
    if lm:
        t = parsedate_to_datetime(lm).timestamp()
        os.utime(dst, (t, t))
    return "받음"


def site_refresher():
    """켜 둔 동안에도 GitHub가 새로 판정한 자료(1번 스크리너·재무)를 10분마다 확인해서 받음"""
    while True:
        time.sleep(SITE_EVERY_SEC)
        try:
            download_site(quiet=True)
        except Exception as e:
            log("GitHub 자료 다시 확인 실패 (10분 뒤 다시):", e)


def download_site(quiet=False):
    files = site_files()
    if not quiet:
        log(f"GitHub 웹 화면 자료 확인 중 ({len(files)}개)")
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(lambda x: (x[0], fetch_if_newer(*x)), files))
    got = [r for r, s in res if s == "받음"]
    bad = [f"{r} {s}" for r, s in res if s not in ("받음", "같음") and not (s.startswith("없음") and r.startswith("data/"))]
    if quiet and not got:
        return
    log(("GitHub 새 자료 " if quiet else "  ") + f"새로 받음 {len(got)}개 · 이미 최신 {len(res) - len(got) - len(bad)}개"
        + (f" · 못 받음 {len(bad)}개" if bad else ""))
    for b in bad[:5]:
        log("   ", b)


# ───────────────────────── 3. 내 스캐너 다시 판정 ─────────────────────────
STATUS = {"started": "", "cycle": 0, "running": "", "market": False, "jobs": {}, "fund": "준비 중"}
JOB_NAMES = {"ma": "월봉 이평 돌파", "candle": "반전 캔들", "swing": "스윙존", "analyzer": "종목분석기", "flow": "수급"}
BIG_FILES = {"chart_data.json", "my_candle_bars.json", "financial_data.json"}   # 화면이 따로 읽는 큰 파일
SITE_EVERY_SEC = 600          # GitHub 웹 화면 자료(1번 스크리너·재무)를 다시 확인하는 간격(초)
MY_FILES = ["my_analyzer.json", "my_candle.json", "my_ma.json", "my_swing.json", "my_flow.json", "my_amount.json"]


def market_open(t=None):
    t = t or datetime.now(KST)
    hm = t.hour * 100 + t.minute
    return t.weekday() < 5 and 855 <= hm <= 1545


def run_job(name, fn):
    j = STATUS["jobs"].setdefault(name, {})
    STATUS["running"] = JOB_NAMES[name]
    t0 = time.time()
    log(f"▶ {JOB_NAMES[name]} 판정 시작")
    try:
        fn()
        j.update(ok=datetime.now(KST).strftime("%H:%M:%S"), took=round(time.time() - t0), error="")
        log(f"✔ {JOB_NAMES[name]} 끝 ({time.time() - t0:.0f}초)")
    except Exception as e:
        j.update(error=str(e)[:200], failed=datetime.now(KST).strftime("%H:%M:%S"))
        log(f"✖ {JOB_NAMES[name]} 실패 — 화면에는 그 전 결과가 남아 있어요: {e}")
        traceback.print_exc()
    finally:
        STATUS["running"] = ""


def scanner_loop():
    import run_my
    cs = run_my.load("candle_scan")          # 반전 캔들: 받아 둔 캔들을 기억해 두고 다음부터 오늘 캔들만 고침
    first_candle, flow_at = [True], [0.0]

    def candle():
        run_my.run_candle(cs, refresh=not first_candle[0])
        first_candle[0] = False

    while True:
        t0 = time.time()
        STATUS["market"] = market_open()
        for name, fn in (("ma", run_my.run_ma), ("candle", candle), ("swing", run_my.run_swing),
                         ("analyzer", run_my.run_analyzer)):
            run_job(name, fn)
        if time.time() - flow_at[0] >= FLOW_EVERY_SEC:
            run_job("flow", run_my.run_flow)
            flow_at[0] = time.time()
        STATUS["cycle"] += 1
        log(f"── {STATUS['cycle']}번째 판정 끝 ({time.time() - t0:.0f}초)"
            + ("" if market_open() else " · 장 시간이 아니라 다음 장 시작(평일 08:55)까지 쉽니다"))
        while True:
            STATUS["market"] = market_open()
            if STATUS["market"] and time.time() - t0 >= MIN_CYCLE_SEC:
                break
            time.sleep(15)


# ───────────────────────── 📊 펀더멘탈 (pick_alert.py 그대로) ─────────────────────────
FUND = {"P": None, "all": {}, "theme": {}, "ready": threading.Event(), "cache": {}, "lock": threading.Lock()}


def fund_prepare():
    try:
        import run_my
        P = run_my.load("pick_alert")
        FUND["all"] = {x["코드"]: x for x in P.전체종목_가져오기()}
        try:
            FUND["theme"] = P.테마_가져오기()           # my_scanners/theme_map.json (하루 한 번)
        except Exception as e:
            log("  펀더멘탈: 테마를 못 받았어요 —", e)
        FUND["P"] = P
        STATUS["fund"] = "준비됨"
        log(f"📊 펀더멘탈 준비됨 (일반주 {len(FUND['all'])}종목)")
    except Exception as e:
        STATUS["fund"] = f"준비 실패: {e}"
        log("📊 펀더멘탈 준비 실패:", e)
    finally:
        FUND["ready"].set()


def fund_stock(code):
    """pick_alert.py /api/stock 과 같음: 종목 하나 자료 (10분 동안 기억)"""
    with FUND["lock"]:
        hit = FUND["cache"].get(code)
    if hit and time.time() - hit[0] < 600:
        return hit[1], hit[2]
    s = dict(FUND["all"][code])
    log(f"📊 펀더멘탈 자료 받는 중: {s['이름']}({code})")
    d = FUND["P"].한종목자료(s, FUND["theme"])
    with FUND["lock"]:
        FUND["cache"][code] = (time.time(), d, s)
    return d, s


def fund_page(code):
    P = FUND["P"]
    d, s = fund_stock(code)
    day = (s.get("수급") or {}).get("기준일", "")
    D = {
        "made": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "live": LIVE_SEC,
        "scan": 1, "est": 1 if s.get("추정") else 0, "how": "실시간판에서 연 종목",
        "flowDate": f"{day[:4]}-{day[4:6]}-{day[6:]}" if day else "",
        "conds": [{"k": k, "name": v, "n": 1 if k in d["hits"] else 0} for k, v in P.조건이름.items()],
        "stocks": [d],
        "all": [[x["코드"], x["이름"], x["시장"], x.get("현재가"), x.get("등락"), x.get("시총"),
                 round((x.get("거래대금") or 0) / 100, 2)] for c, x in FUND["all"].items() if c != code],
    }
    data = json.dumps(D, ensure_ascii=False).replace("</", "<\\/")
    page = P.대시보드_틀.replace("/*__DATA__*/null", data)
    page = page.replace('"Malgun Gothic"', 'Gulim,"굴림"')                     # 화면 글꼴은 굴림
    last = "머리(); 열머리표시(); 그리기();"
    if last in page:                                                           # 열자마자 그 종목 창을 띄움
        page = page.replace(last, last + f'\n{{ const q = document.getElementById("q"); q.value = "{code}"; 검색 = "{code}"; 검색표시(); 그리기();'
                                         f' const j = 현재목록.findIndex(x => x.code === "{code}"); if (j >= 0) 열기(j); }}')
    return page


# ───────────────────────── 4. 화면 서버 ─────────────────────────
MIME = {".html": "text/html; charset=utf-8", ".json": "application/json; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
        ".csv": "text/csv; charset=utf-8"}
SRV = {}


def live_bars(code):
    """종목 창 차트: data/bars/{코드}.json 과 같은 모양을 지금 받아서 줌 (오늘 캔들 포함, 종목분석기 chart_bars 그대로)"""
    if "m" not in SRV:
        import run_my
        SRV["m"] = run_my.load("server")
    m = SRV["m"]
    num = lambda v: int(v) if float(v).is_integer() else round(v, 2)
    d = {}
    for tf, k in (("day", "d"), ("week", "w"), ("month", "m")):
        d[k] = [[r[0].replace("-", "")] + [num(x) for x in r[1:6]] for r in m.chart_bars(code, tf)]
    if not d["d"]:
        raise ValueError("일봉 없음")
    return d


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False), MIME[".json"])

    def do_GET(self):
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self.json({"error": str(e)}, 500)
            except Exception:
                pass

    def route(self):
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        q = urllib.parse.parse_qs(u.query)
        code = (q.get("code") or [""])[0]

        if path == "/api/live":
            codes = [c for c in (q.get("codes") or [""])[0].split(",") if re.fullmatch(r"[0-9A-Z]{6}", c)][:2000]
            FUND["ready"].wait(120)
            if not FUND["P"]:
                return self.json({})
            return self.json(FUND["P"].실시간시세(codes))
        if path == "/api/status":
            files = {}
            for f in os.listdir(DATA):
                if f.endswith(".json") and f not in BIG_FILES:
                    try:
                        files[f] = os.stat(os.path.join(DATA, f)).st_mtime_ns
                    except OSError:
                        pass
            return self.json(dict(STATUS, files=files, live=LIVE_SEC, now=datetime.now(KST).strftime("%H:%M:%S")))
        m = re.fullmatch(r"/data/bars/([0-9A-Z]{6})\.json", path)
        if m:
            try:
                return self.json(live_bars(m.group(1)))
            except Exception as e:
                log(f"  차트 실시간 자료 못 받음 {m.group(1)}: {e} — 저장된 것으로 보여 줌")
        if path in ("/fund", "/api/stock", "/api/chart"):
            FUND["ready"].wait(300)
            if not FUND["P"]:
                return self.send(503, f"📊 펀더멘탈을 준비하지 못했어요: {STATUS['fund']}", "text/plain; charset=utf-8")
            if path == "/api/chart":          # 펀더멘탈 화면 안의 차트 (pick_alert.py 와 같음)
                tf = (q.get("tf") or [""])[0]
                if not re.fullmatch(r"[0-9A-Z]{6}", code) or tf not in ("day", "week", "month"):
                    return self.json({"error": "bad request"}, 400)
                try:
                    return self.json({"bars": FUND["P"].차트봉(code, tf)})
                except Exception as e:
                    return self.json({"error": str(e)})
            if code not in FUND["all"]:
                return self.send(404, "일반주 목록에 없는 종목이에요 (ETF·우선주·스팩은 펀더멘탈이 없어요)", "text/plain; charset=utf-8")
            if path == "/api/stock":
                return self.json(fund_stock(code)[0])
            return self.send(200, fund_page(code), MIME[".html"])

        # 그 밖: 저장소 폴더의 파일 (화면·자료)
        if path == "/":
            path = "/" + PAGE
        full = os.path.normpath(os.path.join(ROOT, path.lstrip("/")))
        ext = os.path.splitext(full)[1].lower()
        if not full.startswith(ROOT + os.sep) or ext not in MIME or not os.path.isfile(full):
            return self.send(404, "not found", "text/plain; charset=utf-8")
        for i in range(5):
            try:
                with open(full, "rb") as f:
                    body = f.read()
                break
            except PermissionError:           # 스캐너가 그 파일을 막 바꾸는 중
                time.sleep(0.2)
        else:
            return self.send(503, "busy", "text/plain")
        self.send(200, body, MIME[ext])


def main():
    os.chdir(MY)                     # 원래 스캐너들이 저장본(theme_map.json 등)을 이 폴더에 두게
    sys.path.insert(0, MY)
    print("=" * 60)
    print("  실시간판 — 이 검은 창을 켜 두는 동안 지금 시각 기준으로 보여요")
    print("=" * 60, flush=True)
    self_update()
    check_packages()
    download_site()
    STATUS["started"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")

    server = None
    for port in range(PORT, PORT + 10):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if not server:
        log("!! 화면 서버를 열지 못했어요 (9020~9029 번이 모두 사용 중)")
        input("엔터를 누르면 닫혀요")
        return
    threading.Thread(target=fund_prepare, daemon=True).start()
    threading.Thread(target=scanner_loop, daemon=True).start()
    threading.Thread(target=site_refresher, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    log(f"화면 주소: {url}")
    log("내 스캐너를 지금 시세로 다시 판정하는 중 — 끝날 때마다 화면이 저절로 바뀌어요")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
