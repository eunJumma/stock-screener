# -*- coding: utf-8 -*-
"""
일봉·주봉·월봉 반전 캔들 스캐너
- 거래대금 상위 종목의 일봉·주봉·월봉을 네이버에서 받아 HTML 대시보드로 보여줍니다.
- 조건: 하락 중 → 전 캔들 음봉 → 이번 캔들 시가가 전 종가와 비슷(±%) → 이번 종가 > 전 캔들 시가
- 실행: candle_scan.bat 더블클릭 → 브라우저에서 http://localhost:9020 이 열립니다.
"""
import json, os, re, sys, time, threading, webbrowser
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime

포트 = 9020          # 📊 펀더멘탈(9010)과 겹치지 않게
캔들개수 = 180         # 종목마다 받아올 일봉·주봉·월봉 개수 (차트는 최근 60개, 120이평선 계산에 앞의 120개가 더 필요)
UA = {"User-Agent": "Mozilla/5.0"}


def 가져오기(url, 재시도=3):
    for i in range(재시도):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except Exception:
            if i == 재시도 - 1:
                raise
            time.sleep(1 + i)


def 숫자(글자):
    s = str(글자 or "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return 0.0


def 일반주인가(s):
    if s.get("stockEndType") != "stock":
        return False
    이름, 코드 = s.get("stockName", ""), s.get("itemCode", "")
    if "스팩" in 이름 or "SPAC" in 이름.upper():
        return False
    if not 코드.endswith("0"):            # 우선주 제외
        return False
    if re.search(r"\d?우[A-C]?$|우\(전환\)$", 이름):
        return False
    return True


def 전체종목():
    """코스피·코스닥 일반주 전체 (네이버 시가총액 순위). 쪽 수를 먼저 알아낸 뒤 여러 쪽을 동시에 받음"""
    def 쪽받기(시장, 쪽):
        return json.loads(가져오기(f"https://m.stock.naver.com/api/stocks/marketValue/{시장}?page={쪽}&pageSize=100"))
    첫쪽 = {m: 쪽받기(m, 1) for m in ("KOSPI", "KOSDAQ")}
    할일 = [(m, p) for m, d in 첫쪽.items() for p in range(2, -(-int(d.get("totalCount") or 0) // 100) + 1)]
    진행알림("거래대금 순위 받는 중", 2, len(할일) + 2)

    def 하나(mp):
        try:
            return mp[0], 쪽받기(*mp)
        finally:
            진행하나()
    with ThreadPoolExecutor(4) as ex:
        결과 = [(m, d) for m, d in 첫쪽.items()] + list(ex.map(하나, 할일))

    목록, 본 = [], set()
    for 시장, d in 결과:
        for s in d.get("stocks", []):
            if 일반주인가(s) and s["itemCode"] not in 본:      # 장중 순위가 바뀌며 겹쳐 온 종목은 한 번만
                본.add(s["itemCode"])
                목록.append({
                    "코드": s["itemCode"], "이름": s["stockName"],
                    "시장": "코스피" if 시장 == "KOSPI" else "코스닥",
                    "거래대금": 숫자(s.get("accumulatedTradingValue")),   # 백만원
                    "시가총액": 숫자(s.get("marketValue")),               # 억원
                    "현재가": 숫자(s.get("closePrice")),
                    "등락률": 숫자(s.get("fluctuationsRatio")),           # %
                })
    return 목록


def 캔들(코드, 주기, 개수=None):
    """주기: day, week, month. [날짜, 시가, 고가, 저가, 종가, 거래량] 오래된 것부터"""
    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={코드}&timeframe={주기}&count={개수 or 캔들개수}&requestType=0"
    t = 가져오기(url).decode("euc-kr", "ignore")
    줄 = []
    for m in re.finditer(r'data="([^"]+)"', t):
        p = m.group(1).split("|")
        if len(p) >= 6:
            try:
                줄.append([p[0]] + [float(x) for x in p[1:6]])
            except ValueError:
                pass
    return 줄


def 테마_가져오기(파일=None):
    """네이버 증권 테마 전체 → {종목코드: [[테마이름, 편입사유], ...]}. 하루 한 번만 새로 받고, 같은 날엔 저장본 사용"""
    파일 = 파일 or os.path.join(os.path.dirname(os.path.abspath(__file__)), "candle_theme_map2.json")
    오늘 = datetime.now().strftime("%Y-%m-%d")
    try:
        with open(파일, encoding="utf-8") as fp:
            저장 = json.load(fp)
        if 저장.get("date") == 오늘 and 저장.get("map"):
            print(f"  테마: 오늘 받은 저장본 사용 ({len(저장['themes'])}개)")
            return 저장["map"]
    except Exception:
        pass

    print("  테마 받는 중 (하루 한 번, 1분 정도)...", flush=True)
    # 장중에는 테마 순서가 등락률 따라 계속 바뀌어서 쪽을 넘기는 사이 중복·누락이 생김
    # → 테마 번호로 중복을 없애고, 전체 개수가 다 모일 때까지 몇 번 더 훑음
    모음, 전체수 = {}, None
    for _ in range(10):
        쪽 = 1
        while True:
            d = json.loads(가져오기(f"https://m.stock.naver.com/api/stocks/theme?page={쪽}&pageSize=100"))
            전체수 = d.get("totalCount") or 전체수
            g = d.get("groups", [])
            for x in g:
                모음[x["no"]] = x["name"]
            if len(g) < 100:
                break
            쪽 += 1
        if 전체수 and len(모음) >= 전체수:
            break
    if 전체수 and len(모음) < 전체수:
        print(f"  !! 테마 {전체수}개 중 {len(모음)}개만 받았어요")
    테마들 = list(모음.items())

    def 한테마(t):
        no, 이름 = t
        코드들, 쪽 = [], 1
        try:
            while True:
                d = json.loads(가져오기(f"https://m.stock.naver.com/api/stocks/theme/{no}?page={쪽}&pageSize=100"))
                st = d.get("stocks", [])
                사유 = d.get("themeItemInfoMap") or {}
                코드들 += [(s["itemCode"], 사유.get(s["itemCode"], "")) for s in st]
                if len(st) < 100:
                    break
                쪽 += 1
            return 이름, 코드들, True
        except Exception:
            return 이름, 코드들, False

    지도, 실패 = {}, []
    진행알림("테마 받는 중 (하루 한 번)", 0, len(테마들))
    with ThreadPoolExecutor(4) as ex:
        for 이름, 코드들, 성공 in ex.map(한테마, 테마들):
            진행하나()
            if not 성공:
                실패.append(이름)
            for 코드, 사유 in 코드들:
                if all(x[0] != 이름 for x in 지도.setdefault(코드, [])):
                    지도[코드].append([이름, 사유])
    if 실패 or (전체수 and len(모음) < 전체수):
        if 실패:
            print(f"  !! 테마 {len(실패)}개는 못 받았어요: {', '.join(실패[:5])}")
    else:
        try:
            with open(파일, "w", encoding="utf-8") as fp:
                json.dump({"date": 오늘, "themes": [n for _, n in 테마들], "map": 지도}, fp, ensure_ascii=False)
        except Exception:
            pass
    print(f"  테마 {len(테마들)}개 받음")
    return 지도


최근종목, 테마지도_최근 = {}, {}     # 마지막 '데이터 받기' 결과 (펀더멘탈 화면에서 씀)


# '데이터 받기' 진행 상황 (화면이 1초마다 물어봄)
진행 = {"단계": "", "완료": 0, "전체": 0, "시작": 0}
_진행잠금 = threading.Lock()

def 진행알림(단계, 완료=0, 전체=0):
    with _진행잠금:
        if 단계 != 진행["단계"]:
            진행["시작"] = time.time()
        진행.update(단계=단계, 완료=완료, 전체=전체)

def 진행하나():
    with _진행잠금:
        진행["완료"] += 1


def 수집(종목수):
    진행알림("거래대금 순위 받는 중")
    전체 = 전체종목()
    대상 = sorted([s for s in 전체 if s["거래대금"] > 0], key=lambda s: -s["거래대금"])[:종목수]
    진행알림("일봉·주봉·월봉 받는 중", 0, len(대상))

    def 하나(s):
        try:
            s["일봉"] = 캔들(s["코드"], "day")
            s["주봉"] = 캔들(s["코드"], "week")
            s["월봉"] = 캔들(s["코드"], "month")
        except Exception as e:
            s["오류"] = str(e)
        진행하나()
        return s

    with ThreadPoolExecutor(8) as ex:
        대상 = list(ex.map(하나, 대상))
    진행알림("테마 확인 중")
    try:
        테마지도 = 테마_가져오기()
    except Exception as e:
        print(f"  !! 테마를 못 받았어요: {e}")
        테마지도 = {}
    global 테마지도_최근
    테마지도_최근 = 테마지도
    for s in 대상:
        s["테마"] = sorted([x[0] for x in 테마지도.get(s["코드"], [])], key=lambda x: ("밸류업" in x, x))
        최근종목[s["코드"]] = s
    return {
        "시각": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "전체일반주": len(전체),
        "종목": 대상,
    }


# ── 실시간 새로고침 ──
# 거래대금 순위를 다시 받고,
#  · 전에 받아 둔 종목: 오늘 일봉 1개만 새로 받아서 일봉·주봉·월봉의 마지막(진행 중) 캔들을 고침 (빠름)
#  · 새로 순위에 들어온 종목, 또는 날짜가 바뀐 종목: 일봉·주봉·월봉을 처음부터 다 받음
_수집잠금 = threading.Lock()      # '데이터 받기'와 새로고침이 동시에 돌지 않게


def _마지막캔들고치기(옛, 새날):
    """옛 = 받아 둔 일봉·주봉·월봉, 새날 = 오늘 일봉 새 값 → 고친 일봉·주봉·월봉"""
    전날값 = 옛["일봉"][-1]
    결과 = {"일봉": 옛["일봉"][:-1] + [list(새날)]}
    for k in ("주봉", "월봉"):
        c = 옛.get(k) or []
        if not c:
            return None
        w = list(c[-1])
        if 새날[2] > 0:
            w[2] = max(w[2], 새날[2])                       # 고가
        if 새날[3] > 0:
            w[3] = min(w[3], 새날[3]) if w[3] > 0 else 새날[3]   # 저가
        if 새날[4] > 0:
            w[4] = 새날[4]                                   # 종가 = 지금 가격
        w[5] = w[5] - 전날값[5] + 새날[5]                      # 거래량: 오늘 늘어난 만큼 더함
        결과[k] = c[:-1] + [w]
    return 결과


def 새로고침(종목수):
    진행알림("거래대금 순위 다시 받는 중")
    전체 = 전체종목()
    대상 = sorted([s for s in 전체 if s["거래대금"] > 0], key=lambda s: -s["거래대금"])[:종목수]
    진행알림("바뀐 시세 반영 중", 0, len(대상))
    통계 = {"고침": 0, "새로받음": 0}
    통계잠금 = threading.Lock()

    def 다받기(s):
        s["일봉"] = 캔들(s["코드"], "day")
        s["주봉"] = 캔들(s["코드"], "week")
        s["월봉"] = 캔들(s["코드"], "month")
        return "새로받음"

    def 하나(s):
        try:
            옛 = 최근종목.get(s["코드"])
            방법 = None
            if 옛 and not 옛.get("오류") and 옛.get("일봉"):
                오늘 = 캔들(s["코드"], "day", 1)
                if 오늘 and 오늘[-1][0] == 옛["일봉"][-1][0]:      # 같은 날 → 마지막 캔들만 고침
                    고친 = _마지막캔들고치기(옛, 오늘[-1])
                    if 고친:
                        s.update(고친)
                        방법 = "고침"
            if not 방법:
                방법 = 다받기(s)
            with 통계잠금:
                통계[방법] += 1
        except Exception as e:
            s["오류"] = str(e)
        진행하나()
        return s

    with ThreadPoolExecutor(8) as ex:
        대상 = list(ex.map(하나, 대상))
    global 테마지도_최근
    if not 테마지도_최근:
        진행알림("테마 확인 중")
        try:
            테마지도_최근 = 테마_가져오기()
        except Exception as e:
            print(f"  !! 테마를 못 받았어요: {e}")
    for s in 대상:
        s["테마"] = sorted([x[0] for x in 테마지도_최근.get(s["코드"], [])], key=lambda x: ("밸류업" in x, x))
        최근종목[s["코드"]] = s
        with _펀더잠금:
            _펀더저장.pop(s["코드"], None)        # 펀더멘탈 화면도 새 가격으로 다시 받게
    return {
        "시각": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "전체일반주": len(전체),
        "종목": 대상,
        "새로고침": 통계,
    }


# ── 외국인·기관 순매수 ──
# 네이버는 투자자별 순매수 '수량'과 종가만 줌 → 금액 = 그날 순매수 수량 × 그날 종가 (추정)
# 한 번에 60거래일씩, bizdate 앞 날짜로 거슬러 받음. 받은 건 프로그램이 켜져 있는 동안 기억(10분)
_수급캐시, _수급잠금 = {}, {}
_잠금들 = threading.Lock()

def 수급(code, 시작):
    with _잠금들:
        잠금 = _수급잠금.setdefault(code, threading.Lock())
    with 잠금:
        ent = _수급캐시.get(code)
        if not ent or time.time() - ent["시각"] > 600:
            ent = {"줄": {}, "가장옛날": None, "끝": False, "시각": time.time()}
            _수급캐시[code] = ent
        쪽수 = 0
        while not ent["끝"] and (ent["가장옛날"] is None or ent["가장옛날"] > 시작) and 쪽수 < 30:
            url = f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=60"
            if ent["가장옛날"]:
                url += f"&bizdate={ent['가장옛날']}"          # 이 날짜 '이전' 60거래일
            rows = json.loads(가져오기(url)) or []
            쪽수 += 1
            if not rows:
                ent["끝"] = True
                break
            for x in rows:
                d = x.get("bizdate")
                px = 숫자(x.get("closePrice"))
                fq, oq = 숫자(x.get("foreignerPureBuyQuant")), 숫자(x.get("organPureBuyQuant"))
                ent["줄"][d] = {"날짜": d, "외국인": fq * px, "기관": oq * px}   # 원
            옛 = min(x.get("bizdate") for x in rows)
            if ent["가장옛날"] and 옛 >= ent["가장옛날"]:
                ent["끝"] = True
                break
            ent["가장옛날"] = 옛
            if len(rows) < 60:
                ent["끝"] = True
        return [ent["줄"][d] for d in sorted(ent["줄"]) if d >= 시작]


# ── 📊 펀더멘탈 화면 연결 ──
# 같은 폴더의 pick_alert.py(📊 펀더멘탈)를 불러와서, 펀더멘탈과 똑같은 자료·화면으로 종목을 보여줌
여기 = os.path.dirname(os.path.abspath(__file__))
펀더, 펀더이유 = None, ""
def _펀더불러오기():
    """스캐너 폴더의 pick_alert.py를 불러옴. 내려받으며 'pick_alert (1).py'처럼 이름이 바뀐 것도 찾음"""
    global 펀더, 펀더이유
    import glob, importlib.util
    위 = os.path.dirname(여기)                     # 바탕 화면
    후보 = ([os.path.join(여기, "pick_alert.py")] + sorted(glob.glob(os.path.join(여기, "pick_alert*.py")))
           + [os.path.join(위, "펀더멘탈", "pick_alert.py")] + sorted(glob.glob(os.path.join(위, "펀더멘탈", "pick_alert*.py"))))
    후보 = [p for i, p in enumerate(후보) if os.path.isfile(p) and p not in 후보[:i]]
    # 여러 개 있으면 가장 최근에 저장된 파일을 씀 (예전 pick_alert.py가 새 'pick_alert (1).py'보다 먼저 잡히지 않게)
    후보.sort(key=os.path.getmtime, reverse=True)
    if len(후보) > 1:
        print("  pick_alert 파일이 여러 개 있어요 → 가장 최근 파일을 씀:")
        for p in 후보:
            print(f"    {'▶' if p == 후보[0] else ' '} {datetime.fromtimestamp(os.path.getmtime(p)):%m/%d %H:%M}  {p}")
    if not 후보:
        펀더이유 = f"스캐너 폴더({여기})에도, 옆의 펀더멘탈 폴더({os.path.join(위, '펀더멘탈')})에도 pick_alert.py가 없어요"
        return
    try:
        spec = importlib.util.spec_from_file_location("pick_alert", 후보[0])
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        for 이름 in ("한종목자료", "대시보드_틀", "실시간시세", "조건이름", "실시간간격초"):
            if not hasattr(m, 이름):
                raise AttributeError(f"{os.path.basename(후보[0])}에 '{이름}'이 없어요 (예전 버전일 수 있어요)")
        펀더, 펀더이유 = m, 후보[0]
    except Exception as e:
        펀더이유 = f"{os.path.basename(후보[0])}를 불러오다 오류: {e}"
_펀더불러오기()
_펀더저장, _펀더잠금 = {}, threading.Lock()


def 펀더종목(code):
    """pick_alert 모양의 종목 자료 (최근 '데이터 받기' 결과에서)"""
    s = 최근종목.get(code)
    if not s:
        return None
    return {"코드": s["코드"], "이름": s["이름"], "시장": s["시장"], "거래대금": s["거래대금"],
            "시총": s["시가총액"], "현재가": s["현재가"], "등락": s["등락률"]}


def 빠른한종목자료(s, 테마지도):
    """pick_alert.한종목자료와 같은 결과. 서로 상관없는 자료를 동시에 받아서 빠름
    (추정치·실적·주가·수급·분기를 한꺼번에 → 추정치가 오면 바로 월별 추정·현금흐름)"""
    코드 = s["코드"]
    def 시도(일):
        try:
            return 일()
        except Exception as e:
            print(f"    {s['이름']} 일부 자료 못 받음: {e}")
            return None
    with ThreadPoolExecutor(5) as ex:
        f추정 = ex.submit(시도, lambda: 펀더.fn_추정치(코드))
        f실적 = ex.submit(시도, lambda: 펀더.네이버_실적(코드))
        f주가 = ex.submit(시도, lambda: 펀더.주가흐름(코드, 70))
        f수급 = ex.submit(시도, lambda: 펀더.수급(코드))
        f분기 = ex.submit(시도, lambda: 펀더.분기실적(코드))
        # 기업현황(FnGuide Business Summary) — 예전 pick_alert.py엔 이 기능이 없어서 있을 때만 받음
        f개요 = ex.submit(시도, lambda: 펀더.기업개요(코드)) if hasattr(펀더, "기업개요") else None
        # 현금흐름: 지금 pick_alert.py는 WiseReport 위즈_FCF(연간·분기)를 씀 → s["FCF"], s["FCF분기"]
        #           (예전 pick_alert.py는 현금흐름() → s["현금"]) — 있는 쪽을 씀
        새현금 = hasattr(펀더, "위즈_FCF")
        if 새현금:
            fFCF = ex.submit(시도, lambda: 펀더.위즈_FCF(코드))
            fFCF분기 = ex.submit(시도, lambda: 펀더.위즈_FCF(코드, "Q"))
        추정 = f추정.result()
        f월별 = ex.submit(시도, lambda: 펀더.월별추정(코드, 추정))
        if not 새현금 and hasattr(펀더, "현금흐름"):
            연결 = next(iter((추정 or {}).values()), {}).get("연결", "C")
            f현금 = ex.submit(시도, lambda: 펀더.현금흐름(코드, 연결))
        else:
            f현금 = None
        s["추정"], s["실적"] = 추정, f실적.result()
        s["주가"], s["수급"] = f주가.result() or [], f수급.result()
        s["분기"], s["월별"] = f분기.result() or [], f월별.result() or {}
        if 새현금:
            s["FCF"], s["FCF분기"] = fFCF.result() or [], fFCF분기.result() or []
        if f현금:
            s["현금"] = f현금.result() or {}
        s["개요"] = f개요.result() if f개요 else None
    s["테마"] = sorted(테마지도.get(코드, []), key=lambda x: ("밸류업" in x[0], x[0]))
    d = 펀더.화면자료(s)
    d["hits"] = {k: {"why": 설명, "rank": None} for k, (설명, _) in 펀더.조건검사(s).items()}
    return d


# 받는 중인 종목은 한 번만 받음 (누른 종목·미리 받기가 겹쳐도)
_펀더진행 = {}
_급한받기 = ThreadPoolExecutor(3)      # 누른 종목·마우스 올린 종목 (먼저)
_미리받기 = ThreadPoolExecutor(1)      # 이전·다음 종목 (한가할 때 하나씩)
_펀더목록 = []          # 마지막으로 연 펀더멘탈 화면의 종목 순서 (이전·다음 미리 받기용)


def _펀더받기(code):
    s = 펀더종목(code)
    if not s:
        raise ValueError("스캐너에서 받은 종목이 아니에요")
    테마 = {code: 테마지도_최근.get(code, [])}
    t = time.time()
    d = 빠른한종목자료(dict(s), 테마)
    with _펀더잠금:
        _펀더저장[code] = d
    print(f"  펀더멘탈 자료 받음: {s['이름']}({code}) {time.time()-t:.1f}초", flush=True)
    return d


def 펀더시작(code, 급함=True):
    """받기 시작만 하고 바로 돌아옴 (이미 받았거나 받는 중이면 그대로)"""
    with _펀더잠금:
        if code in _펀더저장 or code in _펀더진행 or code not in 최근종목:
            return _펀더진행.get(code)
        fut = (_급한받기 if 급함 else _미리받기).submit(_펀더받기, code)
        _펀더진행[code] = fut
    fut.add_done_callback(lambda _: _펀더진행.pop(code, None))
    return fut


def 이웃미리받기(code):
    if code in _펀더목록:
        i = _펀더목록.index(code)
        for j in (i + 1, i - 1):
            if 0 <= j < len(_펀더목록):
                펀더시작(_펀더목록[j], 급함=False)


def 펀더자료(code):
    with _펀더잠금:
        d = _펀더저장.get(code)
        fut = _펀더진행.get(code)
    if d is None:
        if fut is None and code in 최근종목:
            fut = _급한받기.submit(_펀더받기, code)      # 미리 받기 줄을 기다리지 않게 바로 받음
            with _펀더잠금:
                _펀더진행.setdefault(code, fut)
        if fut is None:
            raise ValueError("스캐너에서 받은 종목이 아니에요")
        d = fut.result()
    이웃미리받기(code)
    return d


def 펀더화면(code, 목록):
    """펀더멘탈 결과 화면 틀에 스캐너 종목 목록을 넣고, 누른 종목을 바로 여는 화면"""
    목록 = [c for c in 목록 if c in 최근종목] or [code]
    if code not in 목록:
        목록.insert(0, code)
    자료 = {
        "made": datetime.now().strftime("%Y-%m-%d %H:%M"), "live": 펀더.실시간간격초,
        "scan": len(최근종목), "est": 0, "how": "반전 캔들 스캐너", "flowDate": "",
        "conds": [{"k": k, "name": 펀더.조건이름[k], "n": 0} for k in 펀더.조건이름],
        "stocks": [],
        "all": [[s["코드"], s["이름"], s["시장"], s["현재가"], s["등락"], s["시총"], round((s["거래대금"] or 0) / 100, 2)]
                for s in (펀더종목(c) for c in 목록)],
    }
    데이터 = json.dumps(자료, ensure_ascii=False).replace("</", "<\\/")
    문서 = 펀더.대시보드_틀.replace("/*__DATA__*/null", 데이터)
    덧 = """<style>.wrap{display:none!important}html,body{background:transparent!important}</style>
<script>
(function(){
  // 스캐너 종목 순서 그대로 ←/→ 이동, 닫기·테마는 스캐너 화면에 알려 줌
  const 순서 = 나머지.slice();
  const 원래그리기 = 그리기;
  그리기 = function(){ 원래그리기(); 현재목록 = 순서; };
  닫기 = function(){ document.getElementById("ov").classList.remove("on"); 현재i = -1; parent.postMessage({fund:"close"}, "*"); };
  테마검색 = function(t){ parent.postMessage({fund:"theme", t:t}, "*"); };
  현재목록 = 순서;
  // 이평 돌파 화살표: 스캐너에서 이평 돌파로 걸린 캔들 아래에 검정 ▲ + "포킹" 글자 (일봉·주봉·월봉, 3분할·하나 크게 모두)
  const LC = window.LightweightCharts;
  if (LC && LC.createChart) {
    const 봉이름 = {day:"일봉", week:"주봉", month:"월봉"};
    const 주키 = d => { const t = Date.UTC(+d.slice(0,4), +d.slice(4,6)-1, +d.slice(6,8));
      const 요 = (new Date(t).getUTCDay()+6)%%7; return new Date(t - 요*864e5).toISOString().slice(0,10).replace(/-/g,""); };
    const 열쇠 = {일봉: d=>d, 주봉: 주키, 월봉: d=>d.slice(0,6)};
    const 날짜 = t => typeof t === "string" ? t.replace(/-/g,"")
      : typeof t === "object" ? `${t.year}${String(t.month).padStart(2,"0")}${String(t.day).padStart(2,"0")}`
      : new Date(t*1000).toISOString().slice(0,10).replace(/-/g,"");
    const 화살표달기 = (se, data, tf) => {
      const 봉 = 봉이름[tf], s = 현재목록[현재i];
      if (!봉 || !s || !parent.이평화살표) return;
      const 목록 = parent.이평화살표(s.code, 봉); if (!목록.length) return;
      const 표 = new Map(목록.map(x => [x.key, x.ma]));
      const 표시 = [];
      for (const b of data) { const ma = 표.get(열쇠[봉](날짜(b.time))); if (ma) 표시.push({time:b.time, position:"belowBar", color:"#000000", shape:"arrowUp", text:"포킹"}); }
      if (!표시.length) return;
      if (LC.createSeriesMarkers) LC.createSeriesMarkers(se, 표시); else if (se.setMarkers) se.setMarkers(표시);
    };
    const 띠칠하기 = (띠, data, tf) => {
      const 봉 = 봉이름[tf], s = 현재목록[현재i];
      if (!띠 || !봉 || !s || !parent.신호칠) return;
      const 표 = new Set(parent.신호칠(s.code, 봉));
      띠.setData(data.map(b => 표.has(열쇠[봉](날짜(b.time)))
        ? {time:b.time, value:1, color:"rgba(230,255,0,0.55)"}      // 형광 노랑
        : {time:b.time, value:0, color:"rgba(0,0,0,0)"}));
    };
    // 라이브러리 객체는 고칠 수 없게 잠겨 있어서, 같은 내용의 새 객체를 만들어 createChart만 바꿔 끼움
    const 원래 = LC.createChart, 새LC = Object.assign({}, LC);
    window.LightweightCharts = 새LC;
    새LC.createChart = function(el, opt) {
      const ch = 원래.apply(LC, arguments);
      const tf = el && el.dataset ? el.dataset.tf : null;
      const 원래추가 = ch.addSeries;
      ch.addSeries = function(type) {
        // 형광색 신호 띠: 캔들보다 먼저 만들어야 캔들 뒤에 깔림 (미니 차트의 노란 칠과 같은 캔들)
        let 띠 = null;
        if (tf && type === LC.CandlestickSeries && LC.HistogramSeries) {
          try {
            띠 = 원래추가.call(ch, LC.HistogramSeries, {priceScaleId:"신호띠", base:0, priceLineVisible:false, lastValueVisible:false});
            ch.priceScale("신호띠").applyOptions({scaleMargins:{top:0, bottom:0}, visible:false});
          } catch (e) { 띠 = null; }
        }
        const se = 원래추가.apply(ch, arguments);
        if (tf && type === LC.CandlestickSeries) {
          const 원래넣기 = se.setData;
          se.setData = function(data) { const r = 원래넣기.apply(se, arguments); try { 화살표달기(se, data, tf); } catch (e) {} try { 띠칠하기(띠, data, tf); } catch (e) {} return r; };
        }
        return se;
      };
      return ch;
    };
  }
  const i = 순서.findIndex(s => s.code === %s);
  열기(i < 0 ? 0 : i);
  window.focus();
})();
</script>
</body>""" % json.dumps(code)
    i = 문서.rindex("</body>")
    return 문서[:i] + 덧 + 문서[i + len("</body>"):]


def 화면파일():
    """폴더의 candle_scan*.html 중 가장 최근에 저장된 파일 (내려받다 'candle_scan (1).html'처럼 이름이 바뀌어도 새 파일을 씀)"""
    import glob
    후보 = glob.glob(os.path.join(여기, "candle_scan*.html"))
    return max(후보, key=os.path.getmtime) if 후보 else os.path.join(여기, "candle_scan.html")


class 처리기(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def 보내기(self, 본문, 종류):
        b = 본문.encode("utf-8") if isinstance(본문, str) else 본문
        self.send_response(200)
        self.send_header("Content-Type", 종류)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")       # 브라우저가 예전 화면을 저장해 두고 다시 쓰지 않게
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            with open(화면파일(), encoding="utf-8") as f:
                self.보내기(f.read(), "text/html; charset=utf-8")
        elif u.path == "/api/prefetch":
            # 카드에 마우스를 올리면 그 종목 펀더멘탈 자료를 미리 받기 시작
            if 펀더:
                for c in parse_qs(u.query).get("codes", [""])[0].split(",")[:3]:
                    if re.fullmatch(r"[0-9A-Z]{6}", c):
                        펀더시작(c)
            self.보내기("{}", "application/json; charset=utf-8")
        elif u.path == "/api/progress":
            with _진행잠금:
                d = dict(진행, 초=round(time.time() - 진행["시작"]) if 진행["시작"] else 0)
            self.보내기(json.dumps(d, ensure_ascii=False), "application/json; charset=utf-8")
        elif u.path == "/api/hasfund":
            수정 = datetime.fromtimestamp(os.path.getmtime(펀더이유)).strftime("%m/%d %H:%M") if 펀더 else ""
            self.보내기(json.dumps({"ok": 펀더 is not None, "why": 펀더이유, "mtime": 수정}, ensure_ascii=False), "application/json; charset=utf-8")
        elif u.path == "/fund":
            qs = parse_qs(u.query)
            code = qs.get("code", [""])[0]
            목록 = [c for c in qs.get("list", [""])[0].split(",") if re.fullmatch(r"[0-9A-Z]{6}", c)]
            if 펀더 is None or code not in 최근종목:
                self.보내기("<p style='font:16px sans-serif;padding:20px'>펀더멘탈 화면을 열 수 없어요. pick_alert.py가 이 폴더에 있는지, '데이터 받기'를 했는지 확인해 주세요.</p>",
                           "text/html; charset=utf-8")
            else:
                _펀더목록[:] = 목록 or [code]
                펀더시작(code)                       # 화면이 뜨는 동안 미리 받기 시작
                self.보내기(펀더화면(code, 목록), "text/html; charset=utf-8")
        elif u.path == "/api/stock":
            code = parse_qs(u.query).get("code", [""])[0]
            try:
                self.보내기(json.dumps(펀더자료(code), ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                print(f"  펀더멘탈 자료 실패 {code}: {e}")
                self.send_response(500); self.end_headers()
        elif u.path == "/api/flowsum":
            # 수급순 정렬용: 종목마다 최근 5·10·20거래일 외국인·기관 순매수금액 합계 (원, 추정치)
            from datetime import timedelta
            코드들 = [c for c in parse_qs(u.query).get("codes", [""])[0].split(",") if re.fullmatch(r"[0-9A-Z]{6}", c)][:60]
            시작 = (datetime.now() - timedelta(days=50)).strftime("%Y%m%d")      # 20거래일이 넉넉히 들어가는 날짜부터
            def 합(code):
                try:
                    줄 = 수급(code, 시작)
                    d = {"끝": 줄[-1]["날짜"] if 줄 else ""}
                    for n in (5, 10, 20):
                        뒤 = 줄[-n:]
                        d[f"외{n}"] = sum(x["외국인"] for x in 뒤)
                        d[f"기{n}"] = sum(x["기관"] for x in 뒤)
                        d[f"일{n}"] = len(뒤)                 # 실제로 더한 날 수 (상장한 지 얼마 안 되면 n보다 적음)
                    return code, d
                except Exception as e:
                    return code, {"오류": str(e)}
            with ThreadPoolExecutor(6) as ex:
                결과 = dict(ex.map(합, 코드들))
            self.보내기(json.dumps(결과, ensure_ascii=False), "application/json; charset=utf-8")
        elif u.path == "/api/chart":
            # 📊 펀더멘탈 화면의 일봉·주봉·월봉 차트 (pick_alert.py의 차트봉을 그대로 씀)
            qs = parse_qs(u.query)
            code = qs.get("code", [""])[0]; tf = qs.get("tf", [""])[0]
            if not re.fullmatch(r"[0-9A-Z]{6}", code) or tf not in ("day", "week", "month"):
                self.보내기('{"error":"요청 값이 이상해요"}', "application/json; charset=utf-8")
                return
            try:
                if 펀더 is not None and hasattr(펀더, "차트봉"):
                    d = {"bars": 펀더.차트봉(code, tf)}
                else:
                    # 예전 pick_alert.py엔 차트봉이 없음 → 스캐너가 직접 받아서 같은 모양([YYYY-MM-DD, 시가, 고가, 저가, 종가, 거래량])으로 줌
                    d = {"bars": [[f"{x[0][:4]}-{x[0][4:6]}-{x[0][6:8]}"] + x[1:] for x in 캔들(code, tf, {"day": 800, "week": 525, "month": 300}[tf])]}
            except Exception as e:
                print(f"  차트 자료 실패 {code} {tf}: {e}")
                d = {"error": str(e)}
            self.보내기(json.dumps(d, ensure_ascii=False), "application/json; charset=utf-8")
        elif u.path == "/api/live":
            코드들 = [c for c in parse_qs(u.query).get("codes", [""])[0].split(",") if re.fullmatch(r"[0-9A-Z]{6}", c)][:600]
            self.보내기(json.dumps(펀더.실시간시세(코드들) if 펀더 else {}), "application/json; charset=utf-8")
        elif u.path == "/api/flow":
            # 외국인·기관 일별 순매수 (from 날짜부터 오늘까지)
            qs = parse_qs(u.query)
            code = qs.get("code", [""])[0]; 시작 = qs.get("from", ["0"])[0]
            try:
                if not re.fullmatch(r"[0-9A-Z]{6}", code) or not re.fullmatch(r"\d{1,8}", 시작):
                    raise ValueError("요청 값이 이상해요")
                self.보내기(json.dumps({"일별": 수급(code, 시작)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                self.보내기(json.dumps({"오류": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        elif u.path == "/api/scan":
            n = int(parse_qs(u.query).get("n", ["300"])[0])
            n = max(10, min(n, 1000))
            print(f"[{datetime.now():%H:%M:%S}] 거래대금 상위 {n}종목 일봉·주봉·월봉 수집 시작...")
            t = time.time()
            try:
                with _수집잠금:
                    d = 수집(n)
                진행알림("화면 그리는 중")
                print(f"  완료: {len(d['종목'])}종목, {time.time()-t:.0f}초")
                self.보내기(json.dumps(d, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                print("  실패:", e)
                self.보내기(json.dumps({"오류": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        elif u.path == "/api/refresh":
            n = int(parse_qs(u.query).get("n", ["300"])[0])
            n = max(10, min(n, 1000))
            if not _수집잠금.acquire(blocking=False):
                self.보내기(json.dumps({"바쁨": True}), "application/json; charset=utf-8")
                return
            t = time.time()
            try:
                d = 새로고침(n)
                통 = d["새로고침"]
                print(f"[{datetime.now():%H:%M:%S}] 새로고침 {time.time()-t:.0f}초 · 시세 고침 {통['고침']}종목 · 새로 받음 {통['새로받음']}종목")
                self.보내기(json.dumps(d, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                print("  새로고침 실패:", e)
                self.보내기(json.dumps({"오류": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            finally:
                _수집잠금.release()
        else:
            self.send_response(404)
            self.end_headers()


def 포트사용중(p):
    """이미 누가 이 포트에서 듣고 있는지 직접 접속해 봄.
    localhost는 127.0.0.1(IPv4)로도, ::1(IPv6)로도 갈 수 있어서 둘 다 확인
    (윈도우에서는 다른 프로그램이 같은 포트를 쓰고 있어도 열기가 '성공'하는 경우가 있음)"""
    import socket
    for 주소, 종류 in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
        try:
            with socket.socket(종류, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                if s.connect_ex((주소, p)) == 0:
                    return True
        except OSError:
            pass                                 # 이 컴퓨터에 IPv6가 없으면 그냥 넘어감
    return False


class 단독서버(ThreadingHTTPServer):
    allow_reuse_address = False
    def server_bind(self):
        import socket
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):     # 윈도우: 이 포트를 다른 프로그램과 나눠 쓰지 않게
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


if __name__ == "__main__":
    서버 = None
    for p in range(포트, 포트 + 30):          # 9020이 사용 중이면 9021, 9022 … 순서로 빈 포트를 찾음
        if 포트사용중(p):
            print(f"  {p}번 포트는 다른 프로그램이 사용 중 → 다음 번호 확인")
            continue
        try:
            서버 = 단독서버(("127.0.0.1", p), 처리기)
            포트 = p
            break
        except OSError as e:
            print(f"  {p}번 포트 사용 불가: {e}")
    if 서버 is None:
        print("!! 쓸 수 있는 포트를 찾지 못했어요. 이 화면을 캡처해서 보여주세요.")
        raise SystemExit(1)
    print(f"\n일봉·주봉·월봉 반전 캔들 스캐너  →  http://localhost:{포트}")
    print(f"화면 파일: {화면파일()}")
    if 펀더:
        print(f"📊 펀더멘탈 연결됨 ({펀더이유}) → 종목을 누르면 펀더멘탈 화면이 열려요")
    else:
        print(f"!! 📊 펀더멘탈 연결 안 됨: {펀더이유}")
        print("   → 종목을 누르면 3분할 차트만 열려요")
    print("이 창을 닫으면 스캐너가 꺼집니다.\n")
    threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{포트}")).start()
    서버.serve_forever()
