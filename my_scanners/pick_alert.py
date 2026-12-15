# -*- coding: utf-8 -*-
"""
추천주 알림 (13가지 실적·현금흐름 조건)
- 거래대금 상위 N종목(기본 300, 실행할 때 바꿀 수 있음)을 검사해서 조건에 맞는 종목을 카카오톡 '나에게 보내기'로 보냅니다.
- 자료: 네이버 증권(거래대금 순위, 2025 실적, 주가), FnGuide(2026·2027 추정치와 1·3개월 전 추정치),
        네이버 증권 기업분석(WiseReport) 주요재무정보(연간 OCF·CAPEX·FCF 확정 실적 + 추정치)
- 순서: 조건마다 수치가 센 종목부터 (01·02·03 증가율, 04 이익 개선폭, 05 영업익/매출 증가율 배수,
         06 2026E→마지막 추정 증가율, 07 EPS상향률-주가상승률, 08 PER 낮은 순, 09 낙폭 큰 순,
         10 첫 추정해→마지막 추정해 FCF 증가율, 11·13 FCF 수익률 높은 순, 12 FCF 증가율)
- 시험 실행:  python pick_alert.py --test   (카톡을 보내지 않고 결과만 화면에 출력)
- PC 실행:    python pick_alert.py --pc     (결과를 pick_result.html로 저장하고 브라우저로 엶)
              → 실행하면 '거래대금 상위 몇 종목을 검사할까요?'라고 물어봅니다. 그냥 Enter = 기본값
- 종목 수 바로 지정: python pick_alert.py --pc --n 500   (묻지 않고 500종목 검사)
"""
import json, os, sys, time, re, base64, html, threading
import urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

# ============================================================
# 기준값 (여기 숫자만 바꾸면 기준이 바뀝니다)
# ============================================================
조건별최대 = 10              # 카톡에는 조건마다 수치가 센 순서로 이만큼만 (전체는 실행 기록에)
기본_검사종목수 = 300          # 거래대금 상위 몇 종목을 검사할지 (실행할 때 따로 안 정하면 이 값)
기준_01_2026증가 = 30         # 01: 2026 영업이익 추정치가 2025 실적보다 몇 % 이상 많으면
기준_02_2027증가 = 30         # 02: 2027 영업이익이 2026보다 몇 % 이상 많으면
기준_03_추정상향 = 20         # 03: 영업이익 추정치가 3개월 전보다 몇 % 이상 오르면
기준_05_배수 = 2              # 05: 영업이익 증가율이 매출 증가율의 몇 배 이상이면
# 06: 영업이익이 최근 확정 실적 < 2026E < 2027E < 2028E 로 해마다 증가 (2026E 흑자, 2028E 없으면 2027E까지)
기준_07_EPS상향 = 15          # 07: EPS 추정치가 3개월 전보다 몇 % 이상 오르고
기준_07_주가비율 = 0.5        # 07: 주가 3개월 상승률이 EPS 상향률의 이 비율 미만이면
기준_08_이익증가 = 50         # 08: 2026 영업이익이 2025보다 몇 % 이상 늘고
기준_08_PER = 10              # 08: 향후 12개월 PER이 이 값 이하면
기준_09_고점대비 = 20         # 09: 08 충족 + 60거래일 고점보다 몇 % 이상 떨어지면
# 10: FCF가 최근 확정 실적 < 첫 추정해 < 다음 추정해 (< 그다음) 로 해마다 증가 (첫 추정해 FCF 플러스)
# 11: 최근 확정 FCF와 추정치 모든 해(2개 해 이상)의 FCF가 플러스
기준_12_FCF증가 = 30          # 12: 첫 추정해 FCF가 최근 확정 FCF보다 몇 % 이상 많으면
기준_13_FCF수익률 = 10        # 13: 첫 추정해 FCF ÷ 시가총액이 몇 % 이상이면

조건이름 = {
    "01": "2026이익급상승",
    "02": "2027이익급상승",
    "03": "컨센서스급상향",
    "04": "턴어라운드",
    "05": "영업레버리지",
    "06": "추정실적 연속상승",
    "07": "실적상향·주가미반영",
    "08": "업사이클 저평가",
    "09": "업사이클 낙폭과대",
    "10": "FCF 연속증가",
    "11": "FCF 흑자지속",
    "12": "FCF 급증",
    "13": "FCF 수익률",
}

KST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0"}
시험모드 = "--test" in sys.argv
PC모드 = "--pc" in sys.argv      # PC에서 실행: 카톡 대신 결과 화면(HTML)을 엽니다


def 검사종목수_정하기():
    """순서: ① --n 숫자  ② PICK_N 환경변수  ③ PC 실행이면 화면에서 물어보기  ④ 기본값"""
    if "--n" in sys.argv:
        i = sys.argv.index("--n")
        try:
            n = int(sys.argv[i + 1])
            if n > 0:
                return n
        except (IndexError, ValueError):
            pass
        print(f"!! --n 뒤의 숫자를 못 읽어서 기본값 {기본_검사종목수}종목으로 합니다.")
        return 기본_검사종목수
    if os.environ.get("PICK_N", "").strip().isdigit() and int(os.environ["PICK_N"]) > 0:
        return int(os.environ["PICK_N"])
    if PC모드 and sys.stdin and sys.stdin.isatty():
        while True:
            try:
                글 = input(f"거래대금 상위 몇 종목을 검사할까요? (숫자 입력 후 Enter / 그냥 Enter = {기본_검사종목수}): ").strip()
            except EOFError:
                return 기본_검사종목수
            글 = 글.replace(",", "")
            if 글 == "":
                return 기본_검사종목수
            if 글.isdigit() and int(글) > 0:
                return int(글)
            print("  숫자만 입력해 주세요. 예: 500")
    return 기본_검사종목수


검사종목수 = 검사종목수_정하기()


# ============================================================
# 공통: 인터넷에서 가져오기
# ============================================================
def 가져오기(url, 헤더=None, 재시도=3):
    h = dict(UA)
    if 헤더:
        h.update(헤더)
    for i in range(재시도):
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except Exception as e:
            if i == 재시도 - 1:
                raise
            time.sleep(1 + i)


def 숫자(글자):
    if 글자 is None:
        return None
    s = str(글자).replace(",", "").strip()
    if s in ("", "-", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


# ============================================================
# 1단계: 거래대금 상위 종목 고르기 (네이버)
# ============================================================
def 일반주인가(s):
    if s.get("stockEndType") != "stock":
        return False
    이름 = s.get("stockName", "")
    코드 = s.get("itemCode", "")
    if "스팩" in 이름 or "SPAC" in 이름.upper():
        return False
    if not 코드.endswith("0"):          # 우선주 코드는 0으로 끝나지 않음
        return False
    if re.search(r"\d?우[A-C]?$|우\(전환\)$", 이름):
        return False
    return True


def 전체종목_가져오기():
    목록 = []
    for 시장 in ("KOSPI", "KOSDAQ"):
        쪽 = 1
        while True:
            url = f"https://m.stock.naver.com/api/stocks/marketValue/{시장}?page={쪽}&pageSize=100"
            d = json.loads(가져오기(url))
            주식들 = d.get("stocks", [])
            for s in 주식들:
                if 일반주인가(s):
                    목록.append({
                        "코드": s["itemCode"],
                        "이름": s["stockName"],
                        "시장": "코스피" if 시장 == "KOSPI" else "코스닥",
                        "거래대금": 숫자(s.get("accumulatedTradingValue")) or 0,  # 백만원
                        "시총": 숫자(s.get("marketValue")),                       # 억원
                        "현재가": 숫자(s.get("closePrice")),
                        "등락": 숫자(s.get("fluctuationsRatio")),
                    })
            if len(주식들) < 100:
                break
            쪽 += 1
            time.sleep(0.1)
    return 목록


def 주가흐름(코드, 개수=70):
    """[(날짜, 시가, 고가, 저가, 종가, 거래량)] 오래된 것부터"""
    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={코드}&timeframe=day&count={개수}&requestType=0"
    t = 가져오기(url).decode("euc-kr", "ignore")
    줄 = []
    for m in re.finditer(r'data="([^"]+)"', t):
        p = m.group(1).split("|")
        if len(p) >= 6:
            try:
                줄.append((p[0], float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5])))
            except ValueError:
                pass
    return 줄


def 차트봉(코드, 봉종류):
    """화면 차트용 일봉·주봉·월봉 [[날짜, 시가, 고가, 저가, 종가, 거래량], ...] 오래된 것부터
    일봉·주봉 = 네이버 fchart / 월봉 = 네이버 api.stock.naver.com (fchart 월봉은 최근 120개월까지만 줘서 80·120이평이 안 그려짐)"""
    if 봉종류 == "month":
        try:
            끝 = datetime.now(KST).strftime("%Y%m%d") + "2359"
            d = json.loads(가져오기(f"https://api.stock.naver.com/chart/domestic/item/{코드}/month?startDateTime=199001010000&endDateTime={끝}"))
            줄 = []
            for x in d:
                c = float(x.get("closePrice") or 0)
                if c <= 0:
                    continue
                o, h, l = (float(x.get(k) or 0) for k in ("openPrice", "highPrice", "lowPrice"))
                if o <= 0:
                    o = h = l = c
                날 = x["localDate"]
                # 아주 옛날 자료 중 액면분할 반영이 안 된 달이 섞여 있음(삼성전자 1990년 초) → 한 달 새 10배 넘게 튀면 그 앞은 버림
                if 줄 and not (0.1 < o / 줄[-1][4] < 10):
                    줄 = []
                줄.append([f"{날[:4]}-{날[4:6]}-{날[6:]}", o, h, l, c, float(x.get("accumulatedTradingVolume") or 0)])
            if len(줄) >= 2:
                return 줄
        except Exception:
            pass     # 실패하면 아래 fchart(최근 120개월)로
    개수 = {"day": 800, "week": 525, "month": 300}[봉종류]
    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={코드}&timeframe={봉종류}&count={개수}&requestType=0"
    t = 가져오기(url).decode("euc-kr", "ignore")
    줄 = []
    for m in re.finditer(r'data="([^"]+)"', t):
        p = m.group(1).split("|")
        if len(p) >= 6 and len(p[0]) == 8:
            try:
                o, h, l, c, v = (float(x) for x in p[1:6])
            except ValueError:
                continue
            if c <= 0:
                continue
            if o <= 0:      # 거래 없던 날은 시가가 0으로 올 수 있어 종가로 채움
                o = h = l = c
            줄.append([f"{p[0][:4]}-{p[0][4:6]}-{p[0][6:]}", o, h, l, c, v])
    return 줄


def 거래대금상위(전체):
    # 장 시작 전에는 네이버가 직전 거래일 거래대금을 보여주는지 확인 못 해서,
    # 값이 거의 비어 있으면 시가총액 상위 종목(시장마다 300개, 검사 종목 수가 더 크면 그만큼)의
    # 직전 거래일 (종가×거래량)으로 대신 계산합니다.
    값있는 = [s for s in 전체 if s["거래대금"] > 0]
    if len(값있는) >= 검사종목수:
        return sorted(전체, key=lambda s: -s["거래대금"])[:검사종목수], "네이버 거래대금"

    print("  거래대금 값이 비어 있어 주가 자료로 직접 계산합니다.")
    후보 = 전체[:]   # marketValue 순서 = 시가총액 순
    시장별 = max(300, 검사종목수)
    코스피 = [s for s in 후보 if s["시장"] == "코스피"][:시장별]
    코스닥 = [s for s in 후보 if s["시장"] == "코스닥"][:시장별]

    def 계산(s):
        try:
            줄 = 주가흐름(s["코드"], 3)
            if 줄:
                s["거래대금"] = 줄[-1][4] * 줄[-1][5] / 1_000_000
        except Exception:
            pass
        return s

    with ThreadPoolExecutor(4) as ex:
        결과 = list(ex.map(계산, 코스피 + 코스닥))
    return sorted(결과, key=lambda s: -s["거래대금"])[:검사종목수], "종가×거래량 계산"


# ============================================================
# 2단계: 종목별 실적·추정치 모으기
# ============================================================
def 네이버_실적(코드):
    """가장 최근 확정 실적 연도의 매출액·영업이익 (억원)"""
    d = json.loads(가져오기(f"https://m.stock.naver.com/api/stock/{코드}/finance/annual"))
    info = d.get("financeInfo") or {}
    확정 = [x for x in info.get("trTitleList", []) if x.get("isConsensus") == "N"]
    if not 확정:
        return None
    키 = 확정[-1]["key"]
    행 = {r["title"]: r["columns"] for r in info.get("rowList", [])}
    값 = lambda 항목, k: 숫자((행.get(항목) or {}).get(k, {}).get("value"))
    return {
        "연도": 키[:4],
        "매출": 값("매출액", 키),
        "영업이익": 값("영업이익", 키),
        "EPS": 값("EPS", 키),
        "지난실적": [{"y": x["key"][:4], "rev": 값("매출액", x["key"]), "op": 값("영업이익", x["key"])} for x in 확정],
    }


FN = "https://wcomp.fnguide.com/CompanyInfo"
FN헤더 = {"X-Requested-With": "XMLHttpRequest"}


def fn_json(url):
    raw = 가져오기(url, FN헤더)
    try:
        return json.loads(raw)
    except Exception:
        return None


def fn_추정치(코드):
    """{'2026': {...}, '2027': {...}} 각 항목은 {'매출':[현재,1M,3M,6M,1Y], '영업이익':[...], 'EPS':[...], 'PER12M':현재}"""
    for 연결 in ("C", "P"):
        y = fn_json(f"{FN}/getCnsTrendYYMM?cmp_cd={코드}&consol_typ={연결}&freq_typ=Y")
        if not y or not isinstance(y.get("dataset"), list) or not y["dataset"]:
            continue
        결과 = {}
        해들 = [항목["YYMM"] for 항목 in y["dataset"][:3]]          # 가까운 세 해 (예: 2026·2027·2028)
        with ThreadPoolExecutor(3) as ex:                           # 세 해를 동시에 받음
            받은 = list(ex.map(lambda ym: fn_json(f"{FN}/getCnsTrend?cmp_cd={코드}&consol_typ={연결}&freq_typ=Y&select_gsym={ym}&data_typ=1"), 해들))
        for ym, d in zip(해들, 받은):
            if not d:
                continue
            행 = {r["ACC_NM"]: [숫자(r.get(f"VAL{i}")) for i in range(1, 6)]
                 for r in d["dataset"].get("data", [])}
            결과[ym[:4]] = {
                "결산": ym,
                "연결": 연결,
                "매출": 행.get("매출액"),
                "영업이익": 행.get("영업이익"),
                "EPS": 행.get("EPS"),
                "PER12M": (행.get("PER(Fwd. 12M)") or [None])[0],
                "PER": (행.get("PER") or [None])[0],
            }
        if 결과:
            return 결과
    return None


def 월별추정(코드, 추정):
    """해마다 영업이익 컨센서스의 월말 값(약 11개월) + 현재. FnGuide '컨센서스 시계열 추이' 자료"""
    결과 = {}
    해목록 = sorted((추정 or {}).items())
    with ThreadPoolExecutor(3) as ex:                               # 해마다 따로 묻는 자료라 동시에 받음
        받은 = list(ex.map(lambda h: fn_json(f"{FN}/getCnsTrendChart?cmp_cd={코드}&consol_typ={h[1].get('연결', 'C')}"
                                            f"&freq_typ=Y&select_gsym={h[1]['결산']}&data_typ=1"), 해목록))
    for (해, 자료), d in zip(해목록, 받은):
        if not (d and isinstance(d.get("dataset"), dict)):
            continue
        줄 = [(r.get("TRD_DT"), r.get("VAL_AVG")) for r in d["dataset"].get("data", []) if r.get("TRD_DT")]
        if not 줄:
            continue
        # FnGuide가 오래된 값(몇 년 전)을 섞어 줄 때가 있어, 최근 12개월 칸을 고정하고 없는 달은 비워 둠
        현재날, 현재값 = 줄[-1]
        월값 = {}
        for 날, 값 in 줄[:-1]:
            yy, mm = int(날[:2]), int(날[3:5])
            월값[(yy, mm)] = (날, 값)
        cy, cm = int(현재날[:2]), int(현재날[3:5])
        칸 = []
        for k in range(11, 0, -1):                 # 현재 달 기준 11개월 전 ~ 1개월 전 월말
            y_, m_ = cy, cm - k
            while m_ <= 0:
                y_, m_ = y_ - 1, m_ + 12
            날, 값 = 월값.get((y_, m_), (f"{y_:02d}/{m_:02d}/00", None))
            칸.append([날, 값])
        칸.append([현재날, 현재값])
        결과[해] = 칸
    return 결과


def 기업개요(코드):
    """FnGuide Snapshot 화면의 Business Summary: {'날짜': '2026/08/31', '제목': '...', '내용': ['...', '...']}"""
    import html as _h
    raw = 가져오기(f"https://wcomp.fnguide.com/?c_id=AA&menu_type=01&cmp_cd={코드}").decode("utf-8", "ignore")
    글 = lambda t: re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", "", t))).strip()
    글 = (lambda f: lambda t: _h.escape(f(t), quote=False))(글)   # 화면에 그대로 넣어도 안전하게
    날 = re.search(r'id="bizSummaryDate"[^>]*>(.*?)</span>', raw, re.S)
    제목 = re.search(r'id="bizSummaryHeader"[^>]*>(.*?)</h3>', raw, re.S)
    목록 = re.search(r'id="bizSummaryContent"[^>]*>(.*?)</ul>', raw, re.S)
    내용 = [글(x) for x in re.split(r"<li[^>]*>", 목록.group(1))] if 목록 else []
    내용 = [x for x in 내용 if x]
    if not 내용:
        return None
    return {"날짜": 글(날.group(1)).strip("[]") if 날 else "", "제목": 글(제목.group(1)) if 제목 else "", "내용": 내용}


위즈 = "https://navercomp.wisereport.co.kr/v2/company"
위즈열쇠 = {"값": None}
위즈잠금 = threading.Lock()


def 위즈열쇠_받기(코드):
    """WiseReport 표를 받으려면 기업분석 페이지에 적힌 encparam 값이 필요함 (한 번 받은 값을 다른 종목에도 씀)"""
    t = 가져오기(f"{위즈}/c1010001.aspx?cmp_cd={코드}").decode("utf-8", "ignore")
    m = re.search(r"encparam\s*:\s*'([^']+)'", t)
    return m.group(1) if m else None


def 위즈_FCF(코드, 주기="Y"):
    """네이버 증권 기업분석(WiseReport) 주요재무정보: OCF(영업활동현금흐름)·CAPEX·FCF, 확정 실적 + 추정치(E). 단위 억원
    주기 "Y"=연간(최근 5년 + 추정 3년), "Q"=분기(최근 5분기, 분기 추정치는 보통 비어 있음)
    확정 실적의 FCF는 OCF − CAPEX (삼성전자·이오테크닉스로 확인), 추정치는 항목마다 따로 낸 컨센서스
    → [{"y": "2025" 또는 "26.2Q", "e": False, "ocf": .., "capex": .., "fcf": ..}, ...] 오래된 것부터"""
    for 번 in range(2):
        with 위즈잠금:
            if not 위즈열쇠["값"] or 번 == 1:
                위즈열쇠["값"] = 위즈열쇠_받기(코드)
            열쇠 = 위즈열쇠["값"]
        if not 열쇠:
            return []
        t = 가져오기(f"{위즈}/ajax/cF1001.aspx?cmp_cd={코드}&fin_typ=0&freq_typ={주기}&encparam={열쇠}",
                     {"Referer": f"{위즈}/c1010001.aspx?cmp_cd={코드}"}, 재시도=2).decode("utf-8", "ignore")
        i = t.find("summary='주요재무정보")
        if i >= 0:
            break
    else:
        return []
    표 = t[i:t.find("</table>", i)]
    머리, _, 몸 = 표.partition("</thead>")
    해들 = []
    for m in re.finditer(r"(\d{4})/(\d{2})\s*(\(E\))?", 머리):
        yy, mm = m.group(1), m.group(2)
        해들.append((yy if 주기 == "Y" else f"{yy[2:]}.{(int(mm) + 2) // 3}Q", bool(m.group(3))))
    행 = {}
    for 이름, 칸들 in re.findall(r"<tr>\s*<th[^>]*>(.*?)</th>(.*?)</tr>", 몸, re.S):
        이름 = re.sub(r"<[^>]+>|\s", "", html.unescape(이름))
        if 이름 in ("영업활동현금흐름", "CAPEX", "FCF") and 이름 not in 행:
            행[이름] = [숫자(v.replace(",", "")) for v in re.findall(r'<td[^>]*title="([^"]*)"', 칸들)]
    결과 = []
    for j, (해, 추정) in enumerate(해들):
        값 = lambda 항목: (행.get(항목) or [])[j] if j < len(행.get(항목) or []) else None
        결과.append({"y": 해, "e": 추정, "ocf": 값("영업활동현금흐름"), "capex": 값("CAPEX"), "fcf": 값("FCF")})
    return 결과


def 투자자일별(코드):
    """최근 20거래일 투자자별 매매 (최근 날짜가 먼저)
    - 수량: 네이버 증권 투자자별 매수·매도·순매수 수량, 한국거래소(KRX)+대체거래소(NXT) 합계
    - 단가: 그날 평균 체결가(다음 증권 거래대금÷거래량), 못 받은 날은 종가
    미래에셋 HTS [0227](실제 금액, 통합)과 삼성전자 비교 시 순매수금액 5·10·20일 0.2~2% 차이"""
    항목 = json.loads(가져오기(f"https://stock.naver.com/api/stockSecurity/investor-trend/v2/domestic/{코드}?exchangeType=all&size=20",
                            재시도=2)).get("items") or []
    체결가 = {}
    try:
        dd = json.loads(가져오기(f"https://finance.daum.net/api/investor/days?symbolCode=A{코드}&page=1&perPage=20&pagination=true",
                                {"Referer": f"https://finance.daum.net/quotes/A{코드}"}, 재시도=2)).get("data") or []
        체결가 = {x["date"][:10]: x["accTradePrice"] / x["accTradeVolume"]
                  for x in dd if x.get("accTradeVolume") and x.get("accTradePrice")}
    except Exception as e:
        print(f"    {코드} 평균 체결가 못 받아서 종가로 계산: {e}")
    날들 = []
    for it in 항목:
        k, n = it.get("krx") or {}, it.get("nxt") or {}
        if not k and not n:
            continue
        def 합(f):
            return (숫자(k.get(f)) or 0) + (숫자(n.get(f)) or 0)
        일 = it.get("localTradedAt") or ""
        단가 = 체결가.get(일) or 숫자(k.get("closingPrice")) or 숫자(n.get("closingPrice"))
        if not 단가:
            continue
        날들.append({"일": 일.replace("-", ""), "단가": 단가,
                     "외순": 합("foreignNetVolume"), "기순": 합("organizationNetVolume"),
                     "외매수": 합("foreignBuyVolume"), "외매도": 합("foreignSellVolume"),
                     "기매수": 합("organizationBuyVolume"), "기매도": 합("organizationSellVolume")})
    return 날들


def 수급(코드):
    """최근 거래일부터 외국인·기관 순매수 금액(억원): 5·10·20일 합계, 연속 순매수 일수, 매수평균·매도평균"""
    try:
        날들 = 투자자일별(코드)
    except Exception as e:
        print(f"    {코드} 투자자별 자료(KRX+NXT) 못 받아서 예전 방식(KRX, 종가)으로 계산: {e}")
        날들 = []
    평균가 = {}
    if 날들:
        외 = [x["외순"] * x["단가"] / 1e8 for x in 날들]
        기 = [x["기순"] * x["단가"] / 1e8 for x in 날들]
        기준일 = 날들[0]["일"]
        # 매수평균 = 기간 매수금액 합 ÷ 매수수량 합 (미래에셋 HTS [0227] '매수평균'과 같은 뜻, 매도평균도 같은 식)
        for 일수 in (5, 10, 20):
            구간 = 날들[:일수]
            for 이름 in ("외매수", "외매도", "기매수", "기매도"):
                수량 = sum(x[이름] for x in 구간)
                평균가[f"{이름}{일수}"] = round(sum(x[이름] * x["단가"] for x in 구간) / 수량) if 수량 > 0 else None
            # 순매수 추정평균가 = 기간 순매수금액 합 ÷ 순매수수량 합 (키움 HTS 방식, 기간 합계가 순매도면 순매도 평균가)
            for 이름, 키 in (("외", "외순"), ("기", "기순")):
                수량 = sum(x[키] for x in 구간)
                평균가[f"{이름}순량{일수}"] = 수량
                평균가[f"{이름}순평{일수}"] = round(sum(x[키] * x["단가"] for x in 구간) / 수량) if 수량 else None
            평균가[f"가저{일수}"] = round(min(x["단가"] for x in 구간))     # 기간 중 하루 평균 체결가의 최저·최고
            평균가[f"가고{일수}"] = round(max(x["단가"] for x in 구간))
    else:
        d = json.loads(가져오기(f"https://m.stock.naver.com/api/stock/{코드}/trend?pageSize=20"))
        외, 기 = [], []
        for x in d:
            가 = 숫자(x.get("closePrice")) or 0
            외.append((숫자(x.get("foreignerPureBuyQuant")) or 0) * 가 / 1e8)
            기.append((숫자(x.get("organPureBuyQuant")) or 0) * 가 / 1e8)
        기준일 = d[0]["bizdate"] if d else ""

    def 연속(값들):
        n = 0
        for v in 값들:
            if v > 0:
                n += 1
            else:
                break
        return n

    return {
        "기준일": 기준일,
        "외5": sum(외[:5]), "기5": sum(기[:5]),
        "외10": sum(외[:10]), "기10": sum(기[:10]),
        "외20": sum(외[:20]), "기20": sum(기[:20]),
        "외연속": 연속(외), "기연속": 연속(기),
        **평균가,
    }


def 테마_가져오기(파일="theme_map.json"):
    """네이버 증권 테마 전체 → {종목코드: [[테마이름, 편입사유], ...]}. 하루 한 번만 새로 받고 나머지는 저장본 사용"""
    오늘 = datetime.now(KST).strftime("%Y-%m-%d")
    try:
        with open(파일, encoding="utf-8") as fp:
            저장 = json.load(fp)
        if 저장.get("date") == 오늘 and 저장.get("map") and 저장.get("ver") == 2:   # ver 2 = 중복·누락 고친 뒤 받은 저장본
            print(f"  테마: 오늘 받은 저장본 사용 ({len(저장['themes'])}개 테마)")
            return 저장["map"]
    except Exception:
        pass

    print("  테마 목록 받는 중 (하루 한 번)...", flush=True)
    # 장중에는 테마 목록 순서가 등락률 따라 계속 바뀌어서, 쪽을 넘기는 사이 같은 테마가 두 번 오거나 빠짐
    # → 테마 번호로 중복을 없애고, 네이버가 알려 준 전체 개수가 다 모일 때까지 몇 번 더 훑음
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
    테마들 = list(모음.items())
    덜받음 = bool(전체수 and len(모음) < 전체수)
    if 덜받음:
        print(f"  !! 테마 {전체수}개 중 {len(모음)}개만 받았어요")

    def 한테마(t):
        no, 이름 = t
        결과, 쪽 = [], 1
        try:
            while True:     # 네이버는 한 번에 100종목까지만 줌
                d = json.loads(가져오기(f"https://m.stock.naver.com/api/stocks/theme/{no}?page={쪽}&pageSize=100"))
                사유 = d.get("themeItemInfoMap") or {}
                주식 = d.get("stocks", [])
                결과 += [(s["itemCode"], 이름, 사유.get(s["itemCode"], "")) for s in 주식]
                if len(주식) < 100:
                    break
                쪽 += 1
        except Exception as e:
            실패.append(이름)
        return 결과

    지도, 실패 = {}, []
    with ThreadPoolExecutor(4) as ex:
        for 줄 in ex.map(한테마, 테마들):
            for 코드, 이름, 사유 in 줄:
                if all(x[0] != 이름 for x in 지도.setdefault(코드, [])):    # 같은 테마가 두 번 붙지 않게
                    지도[코드].append([이름, 사유])
    for 코드 in 지도:
        지도[코드].sort(key=lambda x: x[0])
    if 실패:
        print(f"  !! 테마 {len(실패)}개는 못 받았어요: {', '.join(실패[:5])}")
    if not 지도:
        raise RuntimeError("테마를 하나도 받지 못했어요")
    if 실패 or 덜받음:
        return 지도          # 일부 실패면 저장하지 않고 다음 실행 때 다시 받음
    try:
        with open(파일, "w", encoding="utf-8") as fp:
            json.dump({"date": 오늘, "ver": 2, "themes": [n for _, n in 테마들], "map": 지도}, fp, ensure_ascii=False)
    except Exception:
        pass
    print(f"  테마 {len(테마들)}개 받음")
    return 지도


def 종목자료(s):
    코드 = s["코드"]
    try:
        s["추정"] = fn_추정치(코드)
        if not s["추정"]:
            return s
        s["실적"] = 네이버_실적(코드)
        s["주가"] = 주가흐름(코드, 70)
        try:
            s["FCF"] = 위즈_FCF(코드)
        except Exception:
            s["FCF"] = []
        if PC모드:
            try:
                s["수급"] = 수급(코드)
            except Exception:
                s["수급"] = None
    except Exception as e:
        s["오류"] = str(e)
    return s


# ============================================================
# 3단계: 조건 검사
# ============================================================
def 변화율(새값, 옛값):
    if 새값 is None or 옛값 is None or 옛값 <= 0:
        return None
    return (새값 / 옛값 - 1) * 100


def 첫해둘째해(추정):
    해들 = sorted(추정.keys())
    a = 추정.get(해들[0]) if len(해들) > 0 else None
    b = 추정.get(해들[1]) if len(해들) > 1 else None
    return 해들, a, b


def 조건검사(s):
    걸림 = {}
    추정 = s.get("추정")
    if not 추정:
        return 걸림
    실적 = s.get("실적") or {}
    주가 = s.get("주가") or []
    해들, 첫해, 둘째해 = 첫해둘째해(추정)

    def 값(해자료, 항목, i=0):
        if not 해자료 or not 해자료.get(항목):
            return None
        return 해자료[항목][i]

    op26 = 값(첫해, "영업이익")
    op27 = 값(둘째해, "영업이익")
    매26 = 값(첫해, "매출")
    op25 = 실적.get("영업이익")
    매25 = 실적.get("매출")
    첫해이름 = 해들[0] if 해들 else "?"
    둘째해이름 = 해들[1] if len(해들) > 1 else "?"

    # 실적 연도가 추정 첫해 바로 전 해인지 확인 (아니면 '2025 대비' 계산을 하지 않음)
    전년맞음 = 실적.get("연도") and 해들 and int(실적["연도"]) == int(해들[0]) - 1

    # 01 2026이익급상승 : 2026 영업이익 추정치가 2025 실적보다 30% 이상 (2025 흑자 종목)
    if 전년맞음 and op25 is not None and op25 > 0 and op26 is not None:
        g = 변화율(op26, op25)
        if g is not None and g >= 기준_01_2026증가:
            걸림["01"] = (f"26년 영업익 +{g:.0f}%", g)

    # 02 2027이익급상승 : 2027 영업이익 추정치가 2026보다 30% 이상
    if 둘째해이름 == "2027" and op26 and op26 > 0:
        g = 변화율(op27, op26)
        if g is not None and g >= 기준_02_2027증가:
            걸림["02"] = (f"27년 영업익 +{g:.0f}%", g)

    # 03 컨센서스급상향 : 2026·2027·2028 중 한 해라도 영업이익 추정치가 3개월 전보다 20% 이상
    #    근거에는 세 해의 3개월새·1개월새 변화를 모두 보여줌 (예전 값이 없거나 적자라 계산이 안 되면 '-')
    #    걸리는 기준은 3개월새만 봄 (1개월새는 참고용)
    변화3, 변화1 = [], []
    for 해 in 해들[:3]:
        자료 = 추정.get(해)
        변화3.append((해, 변화율(값(자료, "영업이익", 0), 값(자료, "영업이익", 2))))
        변화1.append((해, 변화율(값(자료, "영업이익", 0), 값(자료, "영업이익", 1))))
    계산됨 = [g for _, g in 변화3 if g is not None]
    if 계산됨 and max(계산됨) >= 기준_03_추정상향:
        줄글 = lambda 변화: " · ".join(f"{해[2:]}년 " + ("-" if g is None else f"{g:+.0f}%") for 해, g in 변화)
        걸림["03"] = (f"3개월새 {줄글(변화3)}\n1개월새 {줄글(변화1)}", max(계산됨))

    # 04 턴어라운드 : 2025 적자 → 2026 흑자 예상, 또는 2026 적자 → 2027 흑자 예상
    if 전년맞음 and op25 is not None and op26 is not None and op25 < 0 < op26:
        걸림["04"] = (f"{실적['연도'][2:]}적자→{첫해이름[2:]}흑자", op26 - op25)
    elif op26 is not None and op27 is not None and op26 < 0 < op27:
        걸림["04"] = (f"{첫해이름[2:]}적자→{둘째해이름[2:]}흑자", op27 - op26)

    # 05 영업레버리지 : 매출 증가 + 영업이익 증가율이 매출 증가율의 2배 이상
    if 전년맞음:
        매g = 변화율(매26, 매25)
        opg = 변화율(op26, op25)
        if 매g is not None and opg is not None and 매g > 0 and opg >= 매g * 기준_05_배수:
            걸림["05"] = (f"매출+{매g:.0f}% 영업익+{opg:.0f}%", opg / 매g)

    # 06 추정실적 연속상승 : 영업이익 막대가 해마다 높아짐 (최근 확정 < 2026E < 2027E < 2028E)
    if 전년맞음 and op25 is not None:
        줄 = [op25] + [값(추정.get(해), "영업이익") for 해 in 해들[:3]]
        while 줄 and 줄[-1] is None:          # 2028E가 없으면 2027E까지
            줄.pop()
        if len(줄) >= 3 and None not in 줄 and 줄[1] > 0 and all(a < b for a, b in zip(줄, 줄[1:])):
            def 억조(v):
                return f"{v / 10000:.1f}조" if abs(v) >= 10000 else f"{v:,.0f}억"
            글 = "→".join(억조(v) for v in 줄)
            걸림["06"] = (f"영업익 {실적['연도'][2:]}→{해들[len(줄) - 2][2:]}E {글}", (줄[-1] / 줄[1] - 1) * 100)

    # 주가 계산 (3개월 ≈ 63거래일, 60거래일 고점)
    현재가 = 주가[-1][4] if 주가 else None
    주가3개월 = None
    if len(주가) >= 64:
        주가3개월 = 변화율(현재가, 주가[-64][4])
    고점60 = max(x[2] for x in 주가[-60:]) if len(주가) >= 60 else None

    # 07 실적상향·주가미반영 : EPS 추정치 3개월새 +15% 이상, 주가 상승률은 그 절반 미만
    epsg = 변화율(값(첫해, "EPS", 0), 값(첫해, "EPS", 2))
    if epsg is not None and epsg >= 기준_07_EPS상향 and 주가3개월 is not None:
        if 주가3개월 < epsg * 기준_07_주가비율:
            걸림["07"] = (f"EPS+{epsg:.0f}% 주가{주가3개월:+.0f}%", epsg - 주가3개월)

    # 08 업사이클 저평가 : 2026 영업이익 +50% 이상 + 12개월 PER 10배 이하
    per = 첫해.get("PER12M") if 첫해 else None
    if 전년맞음:
        opg = 변화율(op26, op25)
        if opg is not None and opg >= 기준_08_이익증가 and per is not None and 0 < per <= 기준_08_PER:
            걸림["08"] = (f"영업익+{opg:.0f}% PER{per:.1f}", -per)
            # 09 업사이클 낙폭과대 : 08 + 60거래일 고점 대비 -20% 이상
            if 현재가 and 고점60:
                낙폭 = (현재가 / 고점60 - 1) * 100
                if 낙폭 <= -기준_09_고점대비:
                    걸림["09"] = (f"PER{per:.1f} 고점대비{낙폭:.0f}%", -낙폭)

    # 10~13 잉여현금흐름(FCF) : WiseReport 연간 FCF (확정 실적 + 추정치)
    fcf = s.get("FCF") or []
    확정 = [x for x in fcf if not x["e"] and x["fcf"] is not None]
    추정들 = []
    for x in fcf:                              # 추정 해를 앞에서부터, 값이 빈 해가 나오면 거기까지
        if x["e"]:
            if x["fcf"] is None:
                break
            추정들.append(x)
    if 확정 and 추정들 and int(추정들[0]["y"]) == int(확정[-1]["y"]) + 1:
        최근 = 확정[-1]
        줄 = [최근] + 추정들
        def 억조(v):
            return f"{v / 10000:.1f}조" if abs(v) >= 10000 else f"{v:,.0f}억"
        글 = lambda 목록: "→".join(억조(x["fcf"]) for x in 목록)
        구간 = lambda 목록: f"{목록[0]['y'][2:]}→{목록[-1]['y'][2:]}E"
        첫 = 추정들[0]["fcf"]
        시총 = s.get("시총")
        수익률 = 첫 / 시총 * 100 if 시총 and 시총 > 0 else None

        # 10 FCF 연속증가 : 최근 확정 < 첫 추정해 < 다음 추정해 (< 그다음), 첫 추정해는 플러스
        if len(줄) >= 3 and 첫 > 0 and all(a["fcf"] < b["fcf"] for a, b in zip(줄, 줄[1:])):
            걸림["10"] = (f"FCF {구간(줄)} {글(줄)}", (줄[-1]["fcf"] / 첫 - 1) * 100)

        # 11 FCF 흑자지속 : 최근 확정 + 추정치 모든 해(2개 해 이상) 플러스
        if len(추정들) >= 2 and all(x["fcf"] > 0 for x in 줄):
            걸림["11"] = (f"FCF {구간(줄)} 모두 흑자 {글(줄)}", 수익률 if 수익률 is not None else 0)

        # 12 FCF 급증 : 첫 추정해 FCF가 최근 확정 FCF(플러스)보다 30% 이상
        g = 변화율(첫, 최근["fcf"])
        if g is not None and g >= 기준_12_FCF증가:
            걸림["12"] = (f"{추정들[0]['y'][2:]}E FCF +{g:.0f}% ({억조(최근['fcf'])}→{억조(첫)})", g)

        # 13 FCF 수익률 : 첫 추정해 FCF ÷ 시가총액 10% 이상
        if 수익률 is not None and 수익률 >= 기준_13_FCF수익률:
            걸림["13"] = (f"{추정들[0]['y'][2:]}E FCF수익률 {수익률:.1f}% (FCF {억조(첫)}·시총 {억조(시총)})", 수익률)
    return 걸림


# ============================================================
# 4단계: 카카오톡 보내기 (RSI 알림과 같은 방식)
# ============================================================
def 액세스토큰_받기():
    키 = os.environ.get("KAKAO_REST_KEY", "")
    리프레시 = os.environ.get("KAKAO_REFRESH_TOKEN", "")
    시크릿 = os.environ.get("KAKAO_CLIENT_SECRET", "")
    if not 키 or not 리프레시:
        print("!! 카카오 설정(Secrets)이 없습니다.")
        return None
    p = {"grant_type": "refresh_token", "client_id": 키, "refresh_token": 리프레시}
    if 시크릿:
        p["client_secret"] = 시크릿
    try:
        req = urllib.request.Request("https://kauth.kakao.com/oauth/token",
                                     data=urllib.parse.urlencode(p).encode())
        with urllib.request.urlopen(req, timeout=20) as r:
            결과 = json.load(r)
    except Exception as e:
        print(f"!! 카카오 토큰 발급 실패: {e}")
        try:
            print("   상세:", e.read().decode("utf-8", "ignore"))
        except Exception:
            pass
        return None
    if "refresh_token" in 결과:
        리프레시_자동갱신(결과["refresh_token"])
    return 결과["access_token"]


def 리프레시_자동갱신(새토큰):
    """카카오가 새 리프레시 토큰을 주면 GH_PAT가 있을 때 GitHub Secret을 새 값으로 바꿉니다."""
    pat = os.environ.get("GH_PAT", "")
    저장소 = os.environ.get("GITHUB_REPOSITORY", "")
    if not pat or not 저장소:
        print("  (카카오가 새 토큰을 줬지만 GH_PAT가 없어 자동 갱신은 건너뜀)")
        return
    try:
        from nacl import encoding, public
        h = {"Authorization": f"Bearer {pat}", "Accept": "application/vnd.github+json"}
        키 = json.loads(가져오기(f"https://api.github.com/repos/{저장소}/actions/secrets/public-key", h))
        pk = public.PublicKey(키["key"].encode(), encoding.Base64Encoder())
        암호 = base64.b64encode(public.SealedBox(pk).encrypt(새토큰.encode())).decode()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{저장소}/actions/secrets/KAKAO_REFRESH_TOKEN",
            data=json.dumps({"encrypted_value": 암호, "key_id": 키["key_id"]}).encode(),
            headers=dict(h, **{"Content-Type": "application/json"}), method="PUT")
        urllib.request.urlopen(req, timeout=20)
        print("  카카오 리프레시 토큰 자동 갱신 완료")
    except Exception as e:
        print(f"!! 토큰 자동 갱신 실패: {e}")


def 카카오_보내기(토큰, 내용):
    본문 = json.dumps({
        "object_type": "text",
        "text": 내용,
        "link": {"web_url": "https://m.stock.naver.com/", "mobile_web_url": "https://m.stock.naver.com/"},
        "button_title": "시세 보기",
    }, ensure_ascii=False)
    req = urllib.request.Request(
        "https://kapi.kakao.com/v2/api/talk/memo/default/send",
        data=urllib.parse.urlencode({"template_object": 본문}).encode("utf-8"),
        headers={"Authorization": f"Bearer {토큰}"})
    urllib.request.urlopen(req, timeout=20)


def 메시지_나누기(제목, 줄들, 한도=190):
    """카카오 텍스트 메시지는 200자 제한이 있어 나눠 보냅니다."""
    묶음, 현재 = [], 제목
    for 줄 in 줄들:
        if len(현재) + 1 + len(줄) > 한도:
            묶음.append(현재)
            현재 = 제목 + "(계속)"
        현재 += "\n" + 줄
    묶음.append(현재)
    return 묶음


# ============================================================
# PC용 결과 화면 (HTML)
# ============================================================
def 분기실적(코드):
    """확정 분기: 네이버 / 추정 분기: FnGuide 컨센서스. 단위 억원"""
    줄 = []
    d = json.loads(가져오기(f"https://m.stock.naver.com/api/stock/{코드}/finance/quarter"))
    info = d.get("financeInfo") or {}
    행 = {r["title"]: r["columns"] for r in info.get("rowList", [])}
    값 = lambda 항목, k: 숫자((행.get(항목) or {}).get(k, {}).get("value"))
    for x in info.get("trTitleList", []):
        if x.get("isConsensus") == "N":
            줄.append({"ym": x["key"], "e": False, "rev": 값("매출액", x["key"]), "op": 값("영업이익", x["key"])})
    확정 = {x["ym"] for x in 줄}
    for 연결 in ("C", "P"):
        y = fn_json(f"{FN}/getCnsTrendYYMM?cmp_cd={코드}&consol_typ={연결}&freq_typ=Q")
        if not y or not isinstance(y.get("dataset"), list) or not y["dataset"]:
            continue
        목록 = [항목["YYMM"] for 항목 in y["dataset"] if 항목["YYMM"] not in 확정]
        # 분기마다 따로 묻는 자료라 차례로 받으면 느려서 동시에 받음 (결과 순서는 그대로)
        with ThreadPoolExecutor(4) as ex:
            받은 = list(ex.map(lambda ym: fn_json(f"{FN}/getCnsTrend?cmp_cd={코드}&consol_typ={연결}&freq_typ=Q&select_gsym={ym}&data_typ=1"), 목록))
        for ym, r in zip(목록, 받은):
            if not r:
                continue
            v = {x["ACC_NM"]: 숫자(x.get("VAL1")) for x in r["dataset"].get("data", [])}
            줄.append({"ym": ym, "e": True, "rev": v.get("매출액"), "op": v.get("영업이익")})
        break
    줄.sort(key=lambda x: x["ym"])
    for x in 줄:
        월 = int(x["ym"][4:6])
        x["y"] = f"{x['ym'][2:4]}.{(월 + 2) // 3}Q"
    return 줄


def PEG계산(s):
    """해마다 PEG = 그 해 PER(FnGuide 컨센서스) ÷ 그 해 EPS 증가율(%). 앞 해는 확정 EPS(네이버) 또는 앞 해 추정 EPS"""
    추정 = s.get("추정") or {}
    실적 = s.get("실적") or {}
    해들 = sorted(추정.keys())[:2]                 # 예: 2026, 2027
    줄 = []
    for i, 해 in enumerate(해들):
        자료 = 추정[해]
        eps = (자료.get("EPS") or [None])[0]
        per = 자료.get("PER")
        if i == 0:
            전eps = 실적.get("EPS") if 실적.get("연도") and int(실적["연도"]) == int(해) - 1 else None
            전이름 = 실적.get("연도", "")
        else:
            전eps = (추정[해들[i - 1]].get("EPS") or [None])[0]
            전이름 = 해들[i - 1] + "E"
        증가율 = (eps / 전eps - 1) * 100 if eps is not None and 전eps and 전eps > 0 else None
        if per is None or eps is None:
            peg, 메모 = None, "추정치 없음"
        elif 전eps is None:
            peg, 메모 = None, "앞 해 EPS 없음"
        elif 전eps <= 0:
            peg, 메모 = None, "전년도 적자"
        elif per <= 0 or eps <= 0:
            peg, 메모 = None, "적자 예상"
        elif 증가율 <= 0:
            peg, 메모 = None, "EPS 감소"
        else:
            peg, 메모 = per / 증가율, ""
        줄.append({"y": 해, "from": 전이름, "eps0": 전eps, "eps": eps, "per": per, "g": 증가율, "peg": peg, "note": 메모})
    return 줄


def 실적추이(s):
    """그래프용: 네이버 확정 실적(예: 2023~2025) + FnGuide 추정치(예: 2026E~2028E), 단위 억원"""
    줄 = []
    for x in (s.get("실적") or {}).get("지난실적", []):
        줄.append({"y": x["y"], "e": False, "rev": x["rev"], "op": x["op"]})
    확정해 = {x["y"] for x in 줄}
    for 해, 자료 in sorted((s.get("추정") or {}).items()):
        if 해 in 확정해:
            continue
        줄.append({"y": 해, "e": True,
                   "rev": (자료.get("매출") or [None])[0], "op": (자료.get("영업이익") or [None])[0]})
    return 줄


def 화면자료(s):
    """결과 화면에서 종목 하나를 그릴 때 쓰는 자료 (조건 종목·검색 종목 모두 같은 모양)"""
    주가 = s.get("주가") or []
    현재 = 주가[-1][4] if 주가 else s.get("현재가")
    전일 = 주가[-2][4] if len(주가) >= 2 else None
    q = s.get("수급")
    return {
                    "code": s["코드"], "name": s["이름"], "mkt": s["시장"],
                    "price": 현재, "chg": ((현재 / 전일 - 1) * 100) if 현재 and 전일 else None,
                    "date": 주가[-1][0] if 주가 else "",
                    "hits": {},
                    "cap": s.get("시총"),
                    "fin": 실적추이(s),
                    "qfin": s.get("분기") or [],
                    # 영업이익 추정치의 시점별 값: [1년전, 6개월전, 3개월전, 1개월전, 현재]
                    "cnsm": s.get("월별") or {},
                    # 현금흐름 (WiseReport): 연간 = 확정 실적 + 추정치(e=True), 분기 = 확정 실적
                    "cf": {"y": s.get("FCF") or [], "q": [x for x in (s.get("FCF분기") or []) if not x["e"]]},
                    "peg": PEG계산(s),
                    "cns": {해: list(reversed(자료.get("영업이익"))) for 해, 자료 in sorted((s.get("추정") or {}).items()) if 자료.get("영업이익")},   # FnGuide는 [현재,1개월전,3개월전,6개월전,1년전] 순이라 뒤집음
                    "tv": (s.get("거래대금") or 0) / 100,     # 백만원 → 억원
                    "themes": s.get("테마", []),
                    "biz": s.get("개요"),
                    "flow": None if not q else {kk: round(q[kk], 1) if isinstance(q[kk], float) else q[kk]
                                                 for kk in ("외5", "기5", "외10", "기10", "외20", "기20", "외연속", "기연속",
                                                            *[f"{a}{b}{n}" for a in "외기" for b in ("매수", "매도", "순량", "순평") for n in (5, 10, 20)],
                                                            *[f"{a}{n}" for a in ("가저", "가고") for n in (5, 10, 20)]) if kk in q},
                }


def html_저장(결과, 지금, 대상수, 추정수, 방식, 파일="pick_result.html", 전체=None):
    # 종목별로 묶기 (한 종목이 여러 조건에 걸릴 수 있음)
    종목들 = {}
    for k, 목록 in 결과.items():
        for 순위, (s, 설명, 점수) in enumerate(목록, 1):
            d = 종목들.get(s["코드"])
            if not d:
                d = 종목들[s["코드"]] = 화면자료(s)
            d["hits"][k] = {"why": 설명, "rank": 순위}
    기준일 = next((s["수급"]["기준일"] for 목록 in 결과.values() for s, _, _ in 목록 if s.get("수급")), "")
    자료 = {
        "made": f"{지금:%Y-%m-%d %H:%M}",
        "live": 실시간간격초,
        "scan": 대상수, "est": 추정수, "how": 방식,
        "flowDate": f"{기준일[:4]}-{기준일[4:6]}-{기준일[6:]}" if 기준일 else "",
        "conds": [{"k": k, "name": 조건이름[k], "n": len(v)} for k, v in 결과.items()],
        "stocks": list(종목들.values()),
        # 검색용: 조건에 안 걸린 일반주 전체 [코드, 이름, 시장, 현재가, 등락%, 시총(억), 거래대금(억)]
        "all": [[x["코드"], x["이름"], x["시장"], x.get("현재가"), x.get("등락"), x.get("시총"),
                 round((x.get("거래대금") or 0) / 100, 2)] for x in (전체 or []) if x["코드"] not in 종목들],
    }
    데이터 = json.dumps(자료, ensure_ascii=False).replace("</", "<\\/")
    문서 = 대시보드_틀.replace("/*__DATA__*/null", 데이터)
    with open(파일, "w", encoding="utf-8") as f:
        f.write(문서)
    return 파일


대시보드_틀 = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>📊 펀더멘탈</title>
<script src="https://unpkg.com/lightweight-charts@5.0.8/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root{
  --bg:#0d1117;--panel:#161b22;--panel2:#1c2230;--line:#2a313c;--ink:#e6edf3;--sub:#8b949e;--dim:#6e7681;
  --up:#f85149;--dn:#58a6ff;--acc:#ff6b5e;--gold:#e3b341;
  --c01:#ff7b72;--c02:#ffa657;--c03:#3fb950;--c04:#79c0ff;--c05:#d2a8ff;--c06:#e3b341;--c07:#f778ba;--c08:#56d4dd;--c09:#a5d6ff;--c10:#7ee787;--c11:#bc8cff;--c12:#ffdf5d;--c13:#ff9bce;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 "Malgun Gothic","Apple SD Gothic Neo",sans-serif}
button{font:inherit;color:inherit}
.wrap{max-width:1680px;margin:0 auto;padding:22px 20px 60px}
header{display:flex;flex-wrap:wrap;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:18px}
h1{margin:0;font-size:24px;letter-spacing:-.5px}
h1 span{color:var(--acc)}
.meta{color:var(--sub);font-size:12.5px;margin-top:4px}
.stats{display:flex;gap:10px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 14px;text-align:right}
.stat b{display:block;font-size:18px} .stat small{color:var(--sub);font-size:11.5px}

.cards{display:grid;grid-template-columns:repeat(7,1fr);gap:10px;margin-bottom:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 12px 10px;cursor:pointer;text-align:left;
  position:relative;overflow:hidden;transition:transform .12s,border-color .12s}
.card:hover{transform:translateY(-2px);border-color:#3d4654}
.card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;background:var(--c)}
.card.on{background:var(--panel2);border-color:var(--c);box-shadow:0 0 0 1px var(--c) inset}
.card .no{font-size:11px;color:var(--c);font-weight:700}
.card .nm{font-size:12.5px;margin:2px 0 6px;color:var(--ink);min-height:36px}
.card .n{font-size:24px;font-weight:700;line-height:1}
.card .n small{font-size:12px;color:var(--sub);font-weight:400;margin-left:2px}

.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;background:var(--panel);border:1px solid var(--line);
  border-radius:12px;padding:10px 12px;margin-bottom:12px;position:sticky;top:8px;z-index:5}
.seg{display:flex;background:var(--bg);border:1px solid var(--line);border-radius:9px;padding:2px}
.seg button{border:0;background:none;padding:6px 11px;border-radius:7px;cursor:pointer;font-size:13px;color:var(--sub)}
.seg button.on{background:var(--panel2);color:var(--ink);box-shadow:0 0 0 1px var(--line)}
.fbtn{border:1px solid var(--line);background:var(--bg);color:var(--sub);border-radius:9px;padding:7px 13px;font-size:13px;cursor:pointer}
.fbtn:hover{border-color:var(--sub);color:var(--ink)}
.fbtn.on{background:color-mix(in srgb,var(--up) 18%,transparent);border-color:var(--up);color:var(--ink);font-weight:700}
.fbtn.asc{background:color-mix(in srgb,var(--dn) 18%,transparent);border-color:var(--dn)}
.fbtn i{font-style:normal;margin-left:5px;font-size:11px;color:var(--dim)}
.fbtn.on i{color:var(--up)} .fbtn.asc i{color:var(--dn)}
.lbl{color:var(--dim);font-size:12px;margin-left:4px}
.lvbtn{border:1px solid var(--line);background:var(--bg);color:var(--sub);border-radius:9px;padding:7px 12px;font-size:13px;cursor:pointer;display:inline-flex;align-items:center;gap:6px}
.lvbtn i{width:8px;height:8px;border-radius:50%;background:var(--dim)}
.lvbtn.on{border-color:var(--gold);color:var(--ink)} .lvbtn.on i{background:#3fb950;animation:lvp 1.6s infinite}
@keyframes lvp{50%{opacity:.25}}
td.flash{animation:fl 1.2s}
@keyframes fl{0%{background:color-mix(in srgb,var(--gold) 35%,transparent)}100%{background:transparent}}
.search{margin-left:auto;background:var(--bg);border:1px solid var(--line);border-radius:9px;padding:7px 11px;color:var(--ink);
  font:inherit;font-size:13px;width:180px;ime-mode:active}
.search:focus{outline:none;border-color:var(--sub)}
.sbox{position:relative;margin-left:auto;display:inline-block}
.sbox .search{margin-left:0;padding-right:30px}
.sx{position:absolute;right:4px;top:50%;transform:translateY(-50%);width:24px;height:24px;padding:0;border:0;border-radius:50%;
  background:transparent;color:var(--sub);font-size:14px;line-height:24px;cursor:pointer}
.sx:hover{background:var(--line);color:var(--ink)}
.search:placeholder-shown + .sx{display:none}

.tbl{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:auto}
table{width:100%;border-collapse:collapse;min-width:1100px}
th{position:sticky;top:0;background:var(--panel);color:var(--sub);font-weight:400;font-size:12px;text-align:left;
  padding:10px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
td:last-child{min-width:64px} td{padding:9px 8px;border-bottom:1px solid #20262f;vertical-align:middle}
tbody tr{cursor:pointer;transition:background .1s}
tbody tr:hover{background:#1a212c}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.up{color:var(--up)} .dn{color:var(--dn)} .zero{color:var(--dim)}
.nm{white-space:nowrap} .nm b{font-size:14.5px} .nm small{display:block;color:var(--dim);font-size:11px}
.why{color:var(--sub);font-size:12.5px;white-space:pre-line}
.b{display:inline-block;font-size:11px;font-weight:700;border-radius:5px;padding:1px 6px;margin:1px 2px 1px 0;
  color:var(--c);background:color-mix(in srgb,var(--c) 16%,transparent);border:1px solid color-mix(in srgb,var(--c) 40%,transparent)}
.t{display:inline-block;font-size:11px;border-radius:5px;padding:1px 6px;margin:1px 2px;background:#262c36;color:var(--sub);white-space:nowrap}
.t.both{background:var(--up);color:#fff;font-weight:700}
.th{width:190px;max-width:190px}
.tm{display:inline-block;font-size:11.5px;border-radius:6px;padding:2px 7px;margin:1px 3px 1px 0;background:#1f2a37;color:#a5c8ff;
  border:1px solid #2b3a4d;cursor:pointer;white-space:nowrap;max-width:175px;overflow:hidden;text-overflow:ellipsis;vertical-align:middle}
.tm:hover{border-color:#58a6ff;color:#fff}
.tm.more{background:none;color:var(--dim);border-color:var(--line);cursor:default}
.tbox{margin-bottom:12px;max-height:150px;overflow:auto}
.bizbox{margin-bottom:12px}
.bizt{font-weight:700;color:#f0c674;margin:2px 0 6px}
.bizl{font-size:12.5px;line-height:1.6;padding:3px 0 3px 12px;position:relative}
.bizl::before{content:"·";position:absolute;left:2px;color:var(--dim)}
.trow{display:flex;gap:10px;align-items:baseline;padding:3px 0;border-bottom:1px solid #1d232c}
.trow:last-child{border-bottom:0}
.trow .tm{flex:none}
.trow .why{font-size:12px;line-height:1.5}
.bs{white-space:nowrap}
.b.tip{cursor:help}
#tip{white-space:pre-line;position:fixed;z-index:100;pointer-events:none;background:#0b0f14;border:1px solid #3d4654;border-radius:8px;
  padding:7px 10px;font-size:12.5px;line-height:1.5;box-shadow:0 8px 24px rgba(0,0,0,.5);display:none;max-width:320px}
#tip b{display:block;font-size:12px}
th.srt{cursor:pointer;user-select:none}
th.srt:hover{color:var(--ink)}
th.srt i{font-style:normal;margin-left:3px;font-size:10px}
th.srt.on{color:var(--ink)}
th.srt.on i::after{content:"▼"} th.srt.on.asc i::after{content:"▲"}
.empty{text-align:center;color:var(--sub);padding:40px}
tr.sep td{background:var(--bg);color:var(--gold);font-size:12.5px;padding:8px 10px;cursor:default}
tr.miss{opacity:.85}
.foot{color:var(--dim);font-size:12px;margin-top:12px;line-height:1.7}

/* 3분할 모달 */
.ov{position:fixed;inset:0;background:rgba(1,4,9,.78);display:none;align-items:flex-start;justify-content:center;z-index:50;padding:24px 14px;overflow:auto}
.ov.on{display:flex}
.md{background:var(--panel);border:1px solid var(--line);border-radius:14px;width:min(1500px,100%);padding:18px 18px 16px;box-shadow:0 20px 60px rgba(0,0,0,.5)}
.mh{display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px;margin-bottom:12px}
.mh h2{margin:0;font-size:22px}
.mh .code{color:var(--dim);font-size:13px}
.mh .px{font-size:20px;font-weight:700}
.mh .sp{flex:1}
.ib{border:1px solid var(--line);background:var(--panel2);border-radius:8px;padding:6px 11px;cursor:pointer;font-size:13px;text-decoration:none;color:var(--ink)}
.ib:hover{border-color:var(--sub)}
.info{display:grid;grid-template-columns:1.3fr 1fr 1fr;gap:12px;margin-bottom:12px}
.pg{display:grid;grid-template-columns:repeat(2,1fr);gap:6px;text-align:center}
.pg>div{background:var(--panel);border-radius:8px;padding:6px 4px}
.pg small{display:block;color:var(--dim);font-size:11px}
.pg b{font-size:20px;font-variant-numeric:tabular-nums}
.pg .sub{color:var(--sub);font-size:11px;line-height:1.5;margin-top:2px}
.pg .lo{color:var(--up)} .pg .hi{color:var(--dn)}
.box{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.box h4{margin:0 0 6px;font-size:12px;color:var(--sub);font-weight:400}
.hit{display:flex;gap:8px;align-items:center;padding:3px 0;font-size:13px}
.hit .why{font-size:13px}
.fl{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;text-align:center}
.fl div{background:var(--panel);border-radius:8px;padding:6px 4px}
.fl small{display:block;color:var(--dim);font-size:11px}
.fl b{font-size:15px;font-variant-numeric:tabular-nums}
table.avg{width:100%;min-width:0;margin-top:8px;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
table.avg th,table.avg td{padding:3px 4px;border-bottom:0;white-space:nowrap;text-align:right;border-top:1px solid var(--line);background:none;position:static;width:auto;min-width:0;letter-spacing:0;text-transform:none}
.info>.box{min-width:0}
table.avg th{color:var(--dim);font-weight:400;font-size:11.5px}
table.avg tr:first-child th{border-top:0}
table.avg tr.net td,table.avg tr.net th{background:color-mix(in srgb,var(--gold) 14%,transparent);border-top:1px solid color-mix(in srgb,var(--gold) 45%,transparent);border-bottom:1px solid color-mix(in srgb,var(--gold) 45%,transparent)}
table.avg tr.net th{color:var(--gold);font-weight:700;font-size:12.5px;box-shadow:inset 3px 0 0 var(--gold)}
table.avg tr.net td{font-weight:700;font-size:14px}
table.avg tr.net td small{font-size:12px}
table.avg tr.net td.odd{font-weight:400}
table.avg td em.sd{font-style:normal;font-size:10.5px;color:var(--dn);margin-right:4px}
table.avg td.odd{color:var(--dim)}
table.avg td small{display:block;font-size:11px}
.avgn{color:var(--dim);font-size:11px;margin-top:4px}
.ctabs{display:flex;align-items:center;gap:8px;margin:4px 0 14px}
.ctabs .sepv{width:1px;height:22px;background:var(--line);margin:0 4px}
.ctab{border:1px solid color-mix(in srgb,var(--k) 45%,transparent);background:color-mix(in srgb,var(--k) 8%,transparent);
  color:var(--k);border-radius:8px;padding:7px 14px;font-size:13.5px;cursor:pointer;transition:background .12s}
.ctab:hover{background:color-mix(in srgb,var(--k) 16%,transparent)}
.ctab.on{background:color-mix(in srgb,var(--k) 22%,transparent);border-color:var(--k);font-weight:700}
.charts{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
.charts.one{grid-template-columns:1fr}
.ch .cl{color:var(--k);font-size:13px;font-weight:600;margin:0 0 6px 4px}
.ch .card2{background:#fff;border-radius:10px;padding:6px;overflow:hidden}
.cw{position:relative;cursor:crosshair;line-height:0}
.cw img{width:100%;height:auto;display:block;user-select:none;-webkit-user-drag:none}
.charts:not(.one) .cw img{aspect-ratio:3/2;object-fit:fill}
.cx,.cy{position:absolute;background:#ff1f1f;pointer-events:none;display:none;z-index:2}
.cx{left:0;right:0;height:1px} .cy{top:0;bottom:0;width:1px}
.cw.on .cx,.cw.on .cy{display:block}
.hint{color:var(--dim);font-size:12px;margin-top:10px;text-align:center}
.lc{aspect-ratio:6/4;max-height:72vh;position:relative;line-height:normal}   /* 3분할 차트: 가로:세로 = 6:4 */
.charts.one .lc{aspect-ratio:auto;max-height:none;height:600px}
.lc .ohlc{position:absolute;left:6px;top:4px;z-index:3;pointer-events:none;background:rgba(255,255,255,.88);border:1px solid #e5e7eb;border-radius:6px;
  padding:3px 8px;font-size:12px;color:#374151;line-height:1.55;display:none;font-variant-numeric:tabular-nums}
.lc .ohlc b{color:#111827;margin-right:6px}
.lc .ohlc em{font-style:normal;color:#6b7280;margin:0 2px 0 6px}
.lc .ohlc .u{color:#e0322b}.lc .ohlc .d{color:#1f5fd6}
.lc .hlm{position:absolute;z-index:2;pointer-events:none;display:none;font-size:11px;font-weight:700;white-space:nowrap;
  background:rgba(255,255,255,.85);padding:0 2px;line-height:14px}
.lc .cmsg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#6b7280;font-size:13px;text-align:center;padding:10px}
.clg{display:flex;gap:10px;flex-wrap:wrap;font-size:11.5px;color:#4b5563;padding:6px 4px 2px;line-height:1.4}
.clg span::before{content:"";display:inline-block;width:12px;height:3px;margin-right:4px;vertical-align:middle;background:var(--c)}
.fin{margin-top:22px}
.fin h3{margin:0 0 4px;font-size:15px}
.fin .src{color:var(--dim);font-size:12px;font-weight:400;margin-left:6px}
.fin .lg{color:var(--sub);font-size:12px;margin-bottom:10px;display:flex;gap:14px;flex-wrap:wrap}
.fin .lg i{display:inline-block;width:12px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.fsec{margin-top:12px}
.fgrid3{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
@media (max-width:1100px){.fgrid3{grid-template-columns:1fr}}
.fsh{margin:0 0 8px;font-size:14px;color:var(--ink)}
.fsh small{color:var(--dim);font-weight:400;font-size:12px;margin-left:6px}
.fgrid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.fgrid4{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.fbox h4 .yq{color:var(--gold);font-size:12px;font-weight:700}
.fbox{background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:12px 14px 6px}
.fbox h4{margin:0 0 2px;font-size:14px;display:flex;align-items:baseline;gap:8px}
.fbox h4 small{color:var(--dim);font-weight:400;font-size:11.5px}
.fbox svg{width:100%;height:auto;display:block;overflow:visible}
.fbox .bar:hover{opacity:.8}
@media (max-width:1100px){.fgrid{grid-template-columns:1fr}.fgrid4{grid-template-columns:1fr 1fr}}

@media (max-width:1100px){.cards{grid-template-columns:repeat(4,1fr)}.charts{grid-template-columns:1fr}.info{grid-template-columns:1fr}}
@media (max-width:640px){.cards{grid-template-columns:repeat(2,1fr)}.sbox{width:100%;margin-left:0}.search{width:100%;margin-left:0}.stats{display:none}}
</style></head>
<body><div class="wrap">
<header>
  <div><h1>📊 펀더멘탈</h1><div class="meta" id="meta"></div></div>
  <div class="stats" id="stats"></div>
</header>
<div class="cards" id="cards"></div>
<div class="bar">
  <button class="fbtn" data-v="both5" title="외인·기관 5일 모두 순매수 · 누를 때마다 제자리 → 내림차순 → 오름차순 (외인+기관 합계 기준)">동시수급 5일<i>↕</i></button>
  <button class="fbtn" data-v="both20" title="외인·기관 20일 모두 순매수 · 누를 때마다 제자리 → 내림차순 → 오름차순 (외인+기관 합계 기준)">동시수급 20일<i>↕</i></button>
  <button class="lvbtn" id="live" title="누르면 실시간 새로고침을 멈추거나 다시 켜요"><i></i><span>실시간</span></button>
  <span class="lbl" id="liveInfo"></span>
  <span class="lbl" id="sortInfo"></span>
  <span class="sbox"><input class="search" id="q" placeholder="종목명·코드·테마 검색 (전체 종목)" lang="ko"><button id="qx" class="sx" type="button" aria-label="검색어 지우기" title="지우기">✕</button></span>
</div>
<div class="tbl"><table>
  <thead><tr><th>종목</th><th>테마</th><th class="num">현재가</th><th class="num srt" data-c="chg">등락<i></i></th><th class="num srt" data-c="cap">시가총액<i></i></th><th class="num srt" data-c="tv">거래대금<i></i></th><th class="srt" data-c="hits">걸린 조건<i></i></th><th id="whyH" class="srt" data-c="why">근거<i></i></th>
  <th class="num srt" data-c="외5">외인 5일<i></i></th><th class="num srt" data-c="기5">기관 5일<i></i></th><th class="num srt" data-c="외20">외인 20일<i></i></th><th class="num srt" data-c="기20">기관 20일<i></i></th><th class="srt" data-c="tag">동시수급 10일<i></i></th></tr></thead>
  <tbody id="rows"></tbody>
</table></div>
<div class="foot" id="foot"></div>
</div>

<div id="tip"></div>
<div class="ov" id="ov"><div class="md" id="md"></div></div>

<script>
const D = /*__DATA__*/null;
const C = {}; D.conds.forEach(c => C[c.k] = c);
// 조건에 안 걸린 종목(코스피·코스닥 일반주 전체). 누르면 PC 서버에서 조건 종목과 같은 자료를 받아 옴
const 나머지 = (D.all || []).map(a => ({
  code: a[0], name: a[1], mkt: a[2], price: a[3], chg: a[4], cap: a[5], tv: a[6],
  미충족: true, hits: {}, themes: [], flow: null, fin: [], qfin: [], cf: {}, peg: [], cnsm: {}
}));
const 서버있음 = location.protocol.startsWith("http");
let 열방향 = 1;
let 조건 = "multi", 수급5 = 0, 수급20 = 0, 수급정렬 = "", 정렬 = "", 검색 = "", 현재목록 = [], 현재i = -1;

const fmt = v => v == null ? "-" : Math.round(v).toLocaleString("ko-KR");
const 억 = v => {
  if (v == null) return '<td class="num zero">-</td>';
  const r = Math.round(v);
  if (r === 0) return '<td class="num zero">0</td>';
  return `<td class="num ${r > 0 ? "up" : "dn"}">${r > 0 ? "+" : ""}${r.toLocaleString("ko-KR")}</td>`;
};
const 시총 = v => v == null ? "-" : v >= 10000
  ? (v >= 1000000 ? Math.round(v / 10000).toLocaleString("ko-KR") : (v / 10000).toFixed(1)) + "조"
  : Math.round(v).toLocaleString("ko-KR") + "억";
const 뱃지 = (k, 근거) => 근거
  ? `<span class="b tip" style="--c:var(--c${k})" data-tip="${k} ${C[k].name}|${근거.replace(/"/g, "&quot;")}">${k}</span>`
  : `<span class="b" style="--c:var(--c${k})">${k}</span>`;
const 수급태그 = f => {
  if (!f) return "";
  let h = "";
  if (f["외10"] > 0 && f["기10"] > 0) h += '<span class="t both">쌍끌이</span>';
  if (f["외연속"] >= 3) h += `<span class="t">외인 ${f["외연속"]}일↑</span>`;
  if (f["기연속"] >= 3) h += `<span class="t">기관 ${f["기연속"]}일↑</span>`;
  return h;
};
const 날짜 = d => d ? `${d.slice(4,6)}/${d.slice(6,8)}` : "";

function 머리() {
  document.getElementById("meta").title = 서버있음 ? "현재가·시가총액·거래대금은 실시간으로 새로 받아요" : "시가총액·거래대금은 화면을 만든 시점의 네이버 값";
  document.getElementById("meta").textContent =
    `${D.made} 기준 · 거래대금 상위 ${D.scan}종목(${D.how}) 중 증권사 추정치가 있는 ${D.est}종목 검사`;
  const 겹 = D.stocks.filter(s => Object.keys(s.hits).length >= 2).length;
  const 쌍 = D.stocks.filter(s => s.flow && s.flow["외10"] > 0 && s.flow["기10"] > 0).length;
  document.getElementById("stats").innerHTML =
    `<div class="stat"><b>${D.stocks.length}</b><small>조건 충족 종목</small></div>` +
    `<div class="stat"><b>${겹}</b><small>2개 이상 겹침</small></div>` +
    `<div class="stat"><b class="up">${쌍}</b><small>쌍끌이</small></div>`;
  let h = `<button class="card on" data-k="multi" style="--c:var(--gold)"><div class="no">★</div>
    <div class="nm">여러 조건 동시 충족</div><div class="n">${겹}<small>종목</small></div></button>`;
  D.conds.forEach(c => h += `<button class="card" data-k="${c.k}" style="--c:var(--c${c.k})"><div class="no">${c.k}</div>
    <div class="nm">${c.name}</div><div class="n">${c.n}<small>종목</small></div></button>`);
  const box = document.getElementById("cards"); box.innerHTML = h;
  box.querySelectorAll(".card").forEach(b => b.onclick = () => {
    조건 = b.dataset.k; box.querySelectorAll(".card").forEach(x => x.classList.toggle("on", x === b));
    그리기();
  });
  document.getElementById("foot").innerHTML =
    `수급: 외국인·기관 순매수 금액(억원, 그날 종가×순매수량)${D.flowDate ? ", " + D.flowDate + "까지" : ""} · ` +
    `<span class="up">빨강</span>=순매수 <span class="dn">파랑</span>=순매도 · 쌍끌이=외인·기관 10일 모두 순매수 · 동시수급 10일 정렬=쌍끌이 먼저, 그다음 외인·기관 연속 순매수 일수 합 · 동시수급 5일/20일=외인·기관이 그 기간 모두 순매수<br>` +
    `테마와 편입 사유는 네이버 증권 테마 자료 · 테마를 누르면 같은 테마 종목만 모아 봐요<br>` +
    (서버있음 ? `현재가·등락·시가총액·거래대금은 네이버 실시간 시세로 ${D.live || 10}초마다 새로 받아요 (실적·추정치·수급은 실행할 때 받은 값) · ` : `현재가·등락·시가총액·거래대금은 이 화면을 만든 시점의 네이버 값 · `) + (직접차트() ? `차트는 네이버 일봉·주봉·월봉 시세로 직접 그려요${서버있음 ? "" : " (파일로 열어서 실행할 때 저장한 시세 · " + D.made + "까지)"} (5·10·20·60·80·120·200·240이평 + 거래량, 십자선을 대면 그 봉의 시가·고가·저가·종가, 마우스 휠로 확대·드래그로 이동) · ` : `차트는 네이버 증권 차트 이미지 · `) + `종목을 누르면 일봉·주봉·월봉 3분할 화면이 열려요 (←/→ 키로 이전·다음 종목, Esc로 닫기)` + (직접차트() ? ` · 차트 도구: <a href="https://www.tradingview.com/" target="_blank" style="color:inherit">TradingView Lightweight Charts™</a> (Copyright TradingView, Inc.)` : "");
}

function 테마칩(ts, 최대) {
  if (!ts || !ts.length) return '<span class="zero">-</span>';
  const 보일 = 최대 ? ts.slice(0, 최대) : ts;
  let h = 보일.map(t => `<span class="tm" data-t="${t[0].replace(/"/g, "&quot;")}" title="${t[0].replace(/"/g, "&quot;")}">${t[0]}</span>`).join("");
  if (최대 && ts.length > 최대) h += `<span class="tm more">+${ts.length - 최대}</span>`;
  return h;
}
function 테마검색(이름) {
  const q = document.getElementById("q"); q.value = 이름; 검색 = 이름; 검색표시();
  if (현재i >= 0) 닫기();
  그리기(); window.scrollTo({ top: document.querySelector(".bar").offsetTop - 10, behavior: "smooth" });
}
function 목록() {
  const a = 조건목록();
  const 찾기 = 검색.toLowerCase().replace(/\s/g, "");
  if (!찾기 || 수급5 || 수급20) return a;
  const 같음 = t => t.toLowerCase().replace(/\s/g, "").includes(찾기);
  const 딱맞음 = s => s.name.toLowerCase().replace(/\s/g, "") === 찾기 || s.code === 찾기 ? 0 : 1;
  const 더 = 나머지.filter(s => 같음(s.name) || s.code.includes(찾기) || s.themes.some(t => 같음(t[0])))
    .sort((x, y) => 딱맞음(x) - 딱맞음(y) || (y.cap || 0) - (x.cap || 0)).slice(0, 50);
  return a.concat(더);
}
function 조건목록() {
  const 찾기 = 검색.toLowerCase().replace(/\s/g, "");
  let a = 찾기 ? D.stocks.slice() : D.stocks.filter(s => 조건 === "multi" ? Object.keys(s.hits).length >= 2 : s.hits[조건]);
  a = a.filter(s => {
    const f = s.flow || {};
    if (수급5 && !(f["외5"] > 0 && f["기5"] > 0)) return false;
    if (수급20 && !(f["외20"] > 0 && f["기20"] > 0)) return false;
    return true;
  });
  const 같음 = t => t.toLowerCase().replace(/\s/g, "").includes(찾기);
  if (찾기) a = a.filter(s => 같음(s.name) || s.code.includes(찾기) || s.themes.some(t => 같음(t[0])));
  const 겹 = s => Object.keys(s.hits).length;
  const 기본 = (x, y) => (조건 === "multi" || 검색)
    ? 겹(y) - 겹(x) || x.name.localeCompare(y.name, "ko")      // 여러 조건: 겹친 조건 많은 순
    : x.hits[조건].rank - y.hits[조건].rank;                  // 조건 탭: 그 조건의 수치가 센 순
  if (!정렬 && 찾기) {
    const 이름맞음 = s => (같음(s.name) || s.code.includes(찾기)) ? 0 : 1;
    return a.sort((x, y) => 이름맞음(x) - 이름맞음(y) || 기본(x, y));
  }
  if (!정렬 && 수급정렬) {
    const n = 수급정렬 === "5" ? 5 : 20, 방향 = (n === 5 ? 수급5 : 수급20) === 1 ? 1 : -1;
    const 합 = s => s.flow ? s.flow["외" + n] + s.flow["기" + n] : null;
    return a.sort((x, y) => 방향 * (합(y) - 합(x)) || 기본(x, y));
  }
  if (!정렬) return a.sort(기본);
  const c = 정렬.slice(4);
  const 값 = s => {
    if (c === "chg") return s.chg;
    if (c === "cap") return s.cap;
    if (c === "tv") return s.tv;
    if (c === "hits") return 겹(s);
    if (c === "why") {                                         // 근거 열: 영업익 증가율(%) 순
      const h = s.hits[조건];
      if (!h) return null;
      const m = /영업익\s*\+?(-?[\d.]+)%/.exec(h.why || "");
      if (m) return parseFloat(m[1]);
      return h.rank != null ? -h.rank : null;                  // 영업익 %가 없는 근거는 그 조건의 순위로
    }
    if (!s.flow) return null;
    // '수급' 열: 동시수급 10일(외인·기관 10일 모두 순매수) 먼저, 그다음 외인·기관 연속 순매수 일수 합
    if (c === "tag") return ((s.flow["외10"] > 0 && s.flow["기10"] > 0) ? 1000 : 0) + s.flow["외연속"] + s.flow["기연속"];
    return s.flow[c];
  };
  a.sort((x, y) => {
    const vx = 값(x), vy = 값(y);
    if (vx == null && vy == null) return 기본(x, y);
    if (vx == null) return 1; if (vy == null) return -1;
    return 열방향 * (vy - vx) || 기본(x, y);
  });
  return a;
}

function 그리기() {
  현재목록 = 목록();
  document.getElementById("whyH").style.display = 조건 === "multi" ? "none" : "";
  const tb = document.getElementById("rows");
  if (!현재목록.length) { tb.innerHTML = `<tr><td colspan="${조건 === "multi" ? 12 : 13}" class="empty">${검색 ? `'${검색}' — 이름·코드가 맞는 종목이 없어요` : "해당 종목이 없어요"}</td></tr>`; return; }
  const 칸수 = 조건 === "multi" ? 12 : 13;
  const 첫나머지 = 현재목록.findIndex(s => s.미충족);
  tb.innerHTML = 현재목록.map((s, i) => {
    const ks = Object.keys(s.hits).sort();
    const f = s.flow;
    const 구분 = i === 첫나머지
      ? `<tr class="sep"><td colspan="${칸수}">검사 대상(거래대금 상위 ${D.scan}) 밖의 종목 · 누르면 조건 종목과 같은 자료를 받아 와요</td></tr>` : "";
    if (s.미충족 && !s.받음) return 구분 + `<tr data-i="${i}" class="miss">
      <td class="nm"><b>${s.name}</b><small>${s.mkt} · ${s.code}</small></td>
      <td class="th"><span class="zero">누르면 받아 와요</span></td>
      <td class="num">${fmt(s.price)}</td>
      <td class="num ${s.chg > 0 ? "up" : s.chg < 0 ? "dn" : "zero"}">${s.chg == null ? "-" : (s.chg > 0 ? "+" : "") + s.chg.toFixed(2) + "%"}</td>
      <td class="num">${시총(s.cap)}</td>
      <td class="num">${s.tv ? 시총(s.tv) : "-"}</td>
      <td class="bs"><span class="zero">-</span></td>${조건 === "multi" ? "" : '<td class="why">-</td>'}
      <td class="num zero">-</td><td class="num zero">-</td><td class="num zero">-</td><td class="num zero">-</td><td></td></tr>`;
    return 구분 + `<tr data-i="${i}">
      <td class="nm"><b>${s.name}</b><small>${s.mkt} · ${s.code}</small></td>
      <td class="th">${테마칩(s.themes, 2)}</td>
      <td class="num">${fmt(s.price)}</td>
      <td class="num ${s.chg > 0 ? "up" : s.chg < 0 ? "dn" : "zero"}">${s.chg == null ? "-" : (s.chg > 0 ? "+" : "") + s.chg.toFixed(2) + "%"}</td>
      <td class="num">${시총(s.cap)}</td>
      <td class="num">${s.tv ? 시총(s.tv) : "-"}</td>
      <td class="bs">${ks.map(k => 뱃지(k, s.hits[k].why)).join("")}</td>${조건 === "multi" ? "" : `<td class="why">${s.hits[조건] ? s.hits[조건].why : "-"}</td>`}
      ${억(f && f["외5"])}${억(f && f["기5"])}${억(f && f["외20"])}${억(f && f["기20"])}
      <td>${수급태그(f)}</td></tr>`;
  }).join("");
  tb.querySelectorAll("tr[data-i]").forEach(r => r.onclick = e => {
    const c = e.target.closest(".tm[data-t]");
    if (c) { e.stopPropagation(); 테마검색(c.dataset.t); return; }
    열기(+r.dataset.i);
  });
}

// 매출액·영업이익 추이 (확정 실적은 채운 막대, 추정치는 점선 막대) — 두 그래프를 나란히 놓아 같은 해끼리 비교
function 실적그래프(s) {
  const d = (s.fin || []).filter(x => x.rev != null || x.op != null);
  const q = (s.qfin || []).filter(x => x.e || x.rev != null || x.op != null);   // 추정 분기는 값이 없어도 칸 표시
  const 범례 = `<div class="lg"><span><i style="background:#c9a227"></i>매출액</span><span><i style="background:#e5534b"></i>영업이익</span>
      <span><i style="background:#4a8fe7"></i>영업적자</span><span><i style="border:1.5px dashed var(--sub);background:none"></i>추정치(E)</span>
</div>`;
  // 연간 매출액 · 연간 영업이익 · 분기 매출액 · 분기 영업이익을 한 줄에
  const 칸 = (구분, 이름, 자료, 키, 색, 이익률, 분기) => `<div class="fbox"><h4><span class="yq">${구분}</span>${이름}</h4>${
    자료.length ? 막대그래프(자료, 키, 색, 이익률, 분기) : '<span class="why">자료 없음</span>'}</div>`;
  return `<div class="fin">
    <h3>매출액 · 영업이익 추이 <span class="src">단위 억원 · 확정 실적: 네이버 증권 · 추정치(E): FnGuide 컨센서스</span></h3>
    ${범례}
    <div class="fsec"><div class="fgrid4">
      ${칸("연간", "매출액", d, "rev", "#c9a227", false, false)}${칸("연간", "영업이익", d, "op", "#e5534b", true, false)}
      ${칸("분기", "매출액", q, "rev", "#c9a227", false, true)}${칸("분기", "영업이익", q, "op", "#e5534b", true, true)}
    </div></div>
    ${추정변화(s)}
    ${현금그래프(s)}
  </div>`;
}
function 억단위(v) {
  if (v == null) return "-";
  const a = Math.abs(v);
  return (v < 0 ? "-" : "") + (a >= 10000 ? (a / 10000).toFixed(a >= 1000000 ? 0 : 1) + "조" : Math.round(a).toLocaleString("ko-KR"));
}
function 증감글(v, 전) {
  if (v == null || 전 == null) return ["", "var(--sub)"];
  if (전 <= 0 && v > 0) return ["흑전", "var(--up)"];
  if (전 > 0 && v <= 0) return ["적전", "var(--dn)"];
  if (전 <= 0) return ["적지", "var(--dn)"];
  const g = (v / 전 - 1) * 100;
  // 부호는 +/- 대신 ▲/▼ (분기 그래프처럼 글씨가 작으면 '+'의 세로획이 안 보여 '-'처럼 보이는 문제가 있었음)
  const 크기 = Math.abs(g);
  return [(g > 0 ? "▲" : g < 0 ? "▼" : "") + (크기 >= 100 ? Math.round(크기) : 크기.toFixed(1)) + "%", g > 0 ? "var(--up)" : g < 0 ? "var(--dn)" : "var(--sub)"];
}
// 현금흐름: OCF와 FCF(= OCF - CAPEX)를 나란히. 모두 WiseReport 자료, 연간은 확정 실적 뒤에 추정치(흐린 막대)
function PEG칸(p) {
  if (!p || !p.length) return '<span class="why">자료 없음</span>';
  const 수 = (v, n) => v == null ? "-" : v.toLocaleString("ko-KR", { maximumFractionDigits: n, minimumFractionDigits: n });
  return `<div class="pg">${p.map(x => `<div title="PER ${수(x.per, 2)} ÷ EPS 증가율 ${x.g == null ? "-" : 수(x.g, 1) + "%"} (EPS ${x.from} ${x.eps0 == null ? "-" : Math.round(x.eps0).toLocaleString("ko-KR")}원 → ${x.y}E ${x.eps == null ? "-" : Math.round(x.eps).toLocaleString("ko-KR")}원)">
      <small>${x.y.slice(2)}년 PEG</small>
      <b class="${x.peg == null ? "zero" : x.peg < 1 ? "lo" : "hi"}">${x.peg == null ? "-" : 수(x.peg, 2)}</b>
      <div class="sub">PER ${수(x.per, 1)} · EPS ${x.g == null ? "-" : (x.g > 0 ? "+" : "") + 수(x.g, 1) + "%"}${x.note ? "<br>" + x.note : ""}</div></div>`).join("")}</div>`;
}
function 현금그래프(s) {
  const cf = s.cf || {};
  const 연간 = (cf.y || []).filter(x => !x.e || x.fcf != null || x.ocf != null).map(x => x.e ? { ...x, y: x.y + "E" } : x);
  const 칸 = (구분, 이름, 설명, d, 키, 색, 설비줄) => `<div class="fbox"><h4><span class="yq">${구분}</span>${이름} <small>${설명}</small></h4>${
    d && d.length ? 현금막대(d, 키, 색, 설비줄) : '<span class="why">자료 없음</span>'}</div>`;
  return `<div class="fin">
    <h3>현금흐름 추이 <span class="src">단위 억원 · 네이버 증권 기업분석(WiseReport) 주요재무정보 · 확정 실적 FCF = OCF − CAPEX · E(흐린 막대) = 증권사 컨센서스 (조건 10~13과 같은 숫자)</span></h3>
    <div class="lg"><span><i style="background:#2bb3a3"></i>OCF</span><span><i style="background:#a371f7"></i>FCF</span><span><i style="background:#a371f7;opacity:.45"></i>추정치(E)</span><span><i style="background:#4a8fe7"></i>마이너스(현금 유출)</span></div>
    <div class="fsec"><div class="fgrid4">
      ${칸("연간", "OCF", "(영업활동현금흐름)", 연간, "ocf", "#2bb3a3", false)}${칸("연간", "FCF", "(OCF − CAPEX)", 연간, "fcf", "#a371f7", true)}
      ${칸("분기", "OCF", "(영업활동현금흐름)", cf.q, "ocf", "#2bb3a3", false)}${칸("분기", "FCF", "(OCF − CAPEX)", cf.q, "fcf", "#a371f7", true)}
    </div></div>
  </div>`;
}
function 현금막대(d, 키, 색, 설비줄) {
  const 값들 = d.map(x => x[키]).filter(v => v != null);
  if (!값들.length) return '<span class="why">자료 없음</span>';
  const 음수 = 값들.some(v => v < 0);
  const W = 420, 위 = 26, 아래 = 30 + (설비줄 ? 18 : 0) + (음수 ? 18 : 0), H = 230 + (음수 ? 18 : 0) + (설비줄 ? 18 : 0), 좌 = 78, 우 = 8;
  const 축 = H - 아래 + (음수 ? 18 : 0);
  const 최대 = Math.max(0, ...값들), 최소 = Math.min(0, ...값들), 범위 = (최대 - 최소) || 1;
  const y = v => 위 + (최대 - v) / 범위 * (H - 위 - 아래), 기준선 = y(0);
  const 칸 = (W - 좌 - 우) / d.length, 폭 = Math.min(46, 칸 * 0.56);
  let g = `<line x1="${좌}" x2="${W - 우}" y1="${기준선}" y2="${기준선}" stroke="var(--line)"/>`;
  if (설비줄) g += `<text x="2" y="${축 + 36}" font-size="11" fill="var(--dim)">CAPEX</text>`;
  d.forEach((x, i) => {
    const v = x[키], cx = 좌 + 칸 * (i + .5);
    if (v != null) {
      const y1 = Math.min(y(v), 기준선), h = Math.max(Math.abs(y(v) - 기준선), 1.5);
      const 억글 = n => n == null ? "-" : Math.round(n).toLocaleString("ko-KR") + "억";
      const 툴 = x.e
        ? `${x.y} ${키 === "ocf" ? "OCF" : "FCF"} 추정치 ${억글(v)}` + (키 === "fcf" ? ` (OCF 추정 ${억글(x.ocf)} · CAPEX 추정 ${억글(x.capex)} — 추정치는 항목마다 따로 낸 컨센서스라 OCF−CAPEX와 다를 수 있어요)` : "")
        : `${x.y} ${키 === "ocf" ? "OCF" : "FCF"} ${억글(v)}` + (키 === "fcf" ? ` (OCF ${억글(x.ocf)} − CAPEX ${억글(x.capex)})` : "");
      g += `<rect class="bar" x="${cx - 폭 / 2}" y="${y1}" width="${폭}" height="${h}" rx="3" fill="${v < 0 ? "#4a8fe7" : 색}"${x.e ? ' fill-opacity=".45" stroke="' + (v < 0 ? "#4a8fe7" : 색) + '" stroke-dasharray="3 2"' : ""}><title>${툴}</title></rect>`;
      g += `<text x="${cx}" y="${v >= 0 ? y1 - 5 : y1 + h + 13}" text-anchor="middle" font-size="12" fill="var(--ink)">${억단위(v)}</text>`;
    } else {
      g += `<text x="${cx}" y="${기준선 - 6}" text-anchor="middle" font-size="11" fill="var(--dim)">없음</text>`;
    }
    g += `<text x="${cx}" y="${축 + 18}" text-anchor="middle" font-size="12" fill="var(--sub)">${x.y}</text>`;
    if (설비줄) g += `<text x="${cx}" y="${축 + 36}" text-anchor="middle" font-size="11" fill="var(--dim)">${x.capex == null ? "" : 억단위(-x.capex)}</text>`;
  });
  return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${키} 추이">${g}</svg>`;
}
function 막대그래프(d, 키, 색, 이익률, 분기) {
  const 값들 = d.map(x => x[키]).filter(v => v != null);
  const 음수 = 값들.some(v => v < 0);
  const 비교 = 분기 ? [[1, "전분기 대비"], [4, "전년동기 대비"]] : [[1, "전년 대비"]];
  const W = 420, H = 262 + (음수 ? 18 : 0) + (분기 ? 16 : 0), 위 = 48 + (분기 ? 16 : 0), 아래 = (이익률 ? 46 : 30) + (음수 ? 18 : 0), 좌 = 78, 우 = 8;
  const 축 = H - 아래 + (음수 ? 18 : 0);
  const 최대 = Math.max(0, ...값들), 최소 = Math.min(0, ...값들);
  const 범위 = (최대 - 최소) || 1, 높이 = H - 위 - 아래;
  const y = v => 위 + (최대 - v) / 범위 * 높이, 기준선 = y(0);
  const 칸 = (W - 좌 - 우) / d.length, 폭 = Math.min(46, 칸 * 0.56);
  let g = `<line x1="${좌}" x2="${W - 우}" y1="${기준선}" y2="${기준선}" stroke="var(--line)" stroke-width="1"/>`;
  if (첫추정위치(d) > 0) {
    const x0 = 좌 + 칸 * 첫추정위치(d);
    g += `<line x1="${x0}" x2="${x0}" y1="4" y2="${H - 아래 + 4}" stroke="var(--line)" stroke-dasharray="3 3"/>`;
  }
  비교.forEach(([, 이름], r) => {
    g += `<text x="2" y="${14 + r * 16}" font-size="11" fill="var(--dim)">${이름}</text>`;
  });
  if (이익률) g += `<text x="2" y="${축 + 36}" font-size="11" fill="var(--dim)">영업이익률</text>`;
  d.forEach((x, i) => {
    const v = x[키], cx = 좌 + 칸 * (i + .5);
    const 글들 = 비교.map(([n, 이름]) => [이름, ...증감글(v, i >= n ? d[i - n][키] : null)]);
    글들.forEach(([이름, 글, 색2], r) => {
      g += `<text x="${cx}" y="${14 + r * 16}" text-anchor="middle" font-size="${분기 ? 10 : 11.5}" fill="${색2}">${글}</text>`;
    });
    if (v != null) {
      const 막대색 = v < 0 ? "#4a8fe7" : 색;
      const y1 = Math.min(y(v), 기준선), h = Math.max(Math.abs(y(v) - 기준선), 1.5);
      const 툴 = `${x.y}${x.e ? "E (추정)" : " (확정)"} ${키 === "rev" ? "매출액" : "영업이익"} ${Math.round(v).toLocaleString("ko-KR")}억` +
        글들.filter(z => z[1]).map(z => ` · ${z[0]} ${z[1]}`).join("");
      g += x.e
        ? `<rect class="bar" x="${cx - 폭 / 2}" y="${y1}" width="${폭}" height="${h}" rx="3" fill="${막대색}" fill-opacity=".12" stroke="${막대색}" stroke-width="1.5" stroke-dasharray="4 3"><title>${툴}</title></rect>`
        : `<rect class="bar" x="${cx - 폭 / 2}" y="${y1}" width="${폭}" height="${h}" rx="3" fill="${막대색}"><title>${툴}</title></rect>`;
      const ly = v >= 0 ? y1 - 5 : y1 + h + 13;
      g += `<text x="${cx}" y="${ly}" text-anchor="middle" font-size="12" fill="var(--ink)">${억단위(v)}</text>`;
    } else if (x.e) {
      g += `<rect x="${cx - 폭 / 2}" y="${기준선 - 34}" width="${폭}" height="34" rx="3" fill="none" stroke="var(--line)" stroke-dasharray="3 3"/>`;
      g += `<text x="${cx}" y="${기준선 - 40}" text-anchor="middle" font-size="11" fill="var(--dim)">추정 없음</text>`;
    }
    g += `<text x="${cx}" y="${축 + 18}" text-anchor="middle" font-size="${분기 ? 10.5 : 12}" fill="${x.e ? "var(--dim)" : "var(--sub)"}">${x.y}${x.e ? "E" : ""}</text>`;
    if (이익률) {
      const r = (x.op != null && x.rev) ? x.op / x.rev * 100 : null;
      g += `<text x="${cx}" y="${축 + 36}" text-anchor="middle" font-size="11" fill="var(--dim)">${r == null ? "" : r.toFixed(1) + "%"}</text>`;
    }
  });
  return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${키 === "rev" ? "매출액" : "영업이익"} 추이">${g}</svg>`;
}
// 영업이익 추정치(컨센서스)가 시점별로 어떻게 바뀌었나 — 해마다 1년전→현재 막대 5개
// 영업이익 추정치(컨센서스)가 달마다 어떻게 바뀌었나 — FnGuide 월말 값 + 현재
function 추정변화(s) {
  const m = s.cnsm || {};
  const 해들 = Object.keys(m).filter(해 => (m[해] || []).length).sort();
  if (!해들.length) return "";
  const 칸 = 해들.map(해 => `<div class="fbox"><h4>${해}E 영업이익 추정치</h4>${추정막대(m[해])}</div>`).join("");
  return `<div class="fsec"><h4 class="fsh">영업이익 추정치 변화 <small>증권사 컨센서스(FnGuide) · 매달 말일 값과 현재 · 막대 위: 전월 대비</small></h4>
    <div class="fgrid3">${칸}</div></div>`;
}
function 추정막대(d) {
  // d = [["25/11/28", 값], ..., ["26/10/07", 값]] 마지막이 현재
  const n = d.length;
  const 값들 = d.map(x => x[1]).filter(x => x != null);
  if (!값들.length) return '<span class="why">자료 없음</span>';
  const 음수 = 값들.some(x => x < 0);
  const W = 520, H = 250 + (음수 ? 16 : 0), 위 = 40, 아래 = 34 + (음수 ? 16 : 0), 좌 = 4, 우 = 4;
  const 최대 = Math.max(0, ...값들), 최소 = Math.min(0, ...값들), 범위 = (최대 - 최소) || 1;
  const y = x => 위 + (최대 - x) / 범위 * (H - 위 - 아래), 기준선 = y(0);
  const 칸 = (W - 좌 - 우) / n, 폭 = Math.min(30, 칸 * .62);
  let g = `<line x1="${좌}" x2="${W - 우}" y1="${기준선}" y2="${기준선}" stroke="var(--line)"/>`;
  let 앞 = null;
  d.forEach(([날, x], i) => {
    const cx = 좌 + 칸 * (i + .5), 지금 = i === n - 1;
    const [yy, mm, dd] = (날 || "").split("/");
    const 이름 = 지금 ? "현재" : `${+mm}월`;
    const [글, 색] = (x != null && 앞 != null) ? 증감글(x, 앞) : ["", "var(--sub)"];
    g += `<text x="${cx}" y="14" text-anchor="middle" font-size="10" fill="${색}">${글}</text>`;
    if (x != null) {
      const y1 = Math.min(y(x), 기준선), h = Math.max(Math.abs(y(x) - 기준선), 1.5);
      const 막대색 = x < 0 ? "#4a8fe7" : "#e5534b";
      g += `<rect class="bar" x="${cx - 폭 / 2}" y="${y1}" width="${폭}" height="${h}" rx="3" fill="${막대색}" fill-opacity="${지금 ? 1 : .45}"><title>20${yy}.${mm}${지금 ? "." + dd : " 말"} 추정치 ${Math.round(x).toLocaleString("ko-KR")}억${글 ? " · 전월 대비 " + 글 : ""}</title></rect>`;
      g += `<text x="${cx}" y="${x >= 0 ? y1 - 4 : y1 + h + 11}" text-anchor="middle" font-size="9.5" fill="var(--ink)">${억단위(x)}</text>`;
      앞 = x;
    } else {
      g += `<text x="${cx}" y="${기준선 - 6}" text-anchor="middle" font-size="9.5" fill="var(--dim)">없음</text>`;
    }
    g += `<text x="${cx}" y="${H - 18}" text-anchor="middle" font-size="10.5" fill="${지금 ? "var(--ink)" : "var(--sub)"}" font-weight="${지금 ? 700 : 400}">${이름}</text>`;
    // 해가 바뀌는 달(1월)과 첫 막대에 연도 표시
    if (!지금 && (i === 0 || +mm === 1)) g += `<text x="${cx}" y="${H - 4}" text-anchor="middle" font-size="9.5" fill="var(--dim)">20${yy}</text>`;
    if (지금) g += `<text x="${cx}" y="${H - 4}" text-anchor="middle" font-size="9.5" fill="var(--dim)">${+mm}/${+dd}</text>`;
  });
  return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="월별 추정치 변화">${g}</svg>`;
}
function 첫추정위치(d) { const i = d.findIndex(x => x.e); return i < 0 ? 0 : i; }

const 봉 = [
  { p: "day", 이름: "일봉", 색: "#3fb950" },
  { p: "week", 이름: "주봉", 색: "#f0883e" },
  { p: "month", 이름: "월봉", 색: "#bc8cff" },
];
let 차트모드 = "compare";   // compare = 3분할 비교, 아니면 day/week/month 한 개 크게
// 직접 그리는 차트 (월봉 이평선 돌파 스캐너와 같은 방식): 캔들 + 이평선 + 거래량
// 서버로 열면 /api/chart 에서 그때그때 받고, 파일로 열면 실행할 때 저장한 pick_charts/종목코드.js 를 읽음
const 직접차트 = () => !!window.LightweightCharts;
const 파일요청 = {};        // 코드 → 저장 파일 읽기 약속 (일봉·주봉·월봉 세 칸이 한 파일을 같이 기다림)
const 파일대기 = {};
function 차트자료받음(code, d) {
  ["day", "week", "month"].forEach(tf => { if (d[tf] && d[tf].length) 봉저장[code + "|" + tf] = d[tf]; });
  if (파일대기[code]) 파일대기[code]();
}
function 파일봉(code) {
  if (!파일요청[code]) 파일요청[code] = new Promise(ok => {
    const sc = document.createElement("script");
    파일대기[code] = () => ok(true);
    sc.onerror = () => { delete 파일요청[code]; ok(false); };
    sc.src = `pick_charts/${code}.js`;
    document.head.appendChild(sc);
  });
  return 파일요청[code];
}
function 이미지로(el, code, tf, 글) {
  el.innerHTML = `<img src="https://ssl.pstatic.net/imgfinance/chart/item/candle/${tf}/${code}.png?t=${Date.now()}" alt="" style="width:100%;height:100%;object-fit:contain;display:block">` +
    `<div style="position:absolute;left:6px;top:4px;font-size:11px;color:#6b7280;background:rgba(255,255,255,.9);padding:1px 6px;border-radius:4px">${글}</div>`;
}
// 5 검정 · 10 파랑 · 20 빨강 · 60 초록 · 80 주황 · 120 자홍(#ff00ff) · 200 하늘 · 240 회색
const 이평색 = {5:"#111111",10:"#2563eb",20:"#e11d48",60:"#16a34a",80:"#f59e0b",120:"#ff00ff",200:"#06b6d4",240:"#9ca3af"};
const 모든이평 = [5,10,20,60,80,120,200,240];
const 봉이평 = {day:모든이평, week:모든이평, month:모든이평};
const 날짜글 = t => typeof t === "string" ? t.replace(/-/g, "/")
  : typeof t === "object" ? `${t.year}/${String(t.month).padStart(2, "0")}/${String(t.day).padStart(2, "0")}`
  : (d => `${d.getUTCFullYear()}/${String(d.getUTCMonth() + 1).padStart(2, "0")}/${String(d.getUTCDate()).padStart(2, "0")}`)(new Date(t * 1000));
const 처음봉수 = { compare: 60, one: 200 };   // 처음 보이는 봉 개수: 3분할 60봉, 하나 크게 200봉 (휠·드래그로 더 볼 수 있음)
const 봉저장 = {};          // "코드|봉" → 받은 봉 (같은 종목 다시 볼 때 재사용)
let 차트들 = [], 차트요청 = 0;
function 차트정리() { 차트들.forEach(c => { try { c.remove(); } catch (e) {} }); 차트들 = []; }
function 이평선(t, cl, n) {
  const out = []; let s = 0;
  for (let i = 0; i < cl.length; i++) { s += cl[i]; if (i >= n) s -= cl[i - n]; if (i >= n - 1) out.push({ time: t[i], value: s / n }); }
  return out;
}
function 차트(code, b) {
  if (직접차트()) return `<div class="ch" style="--k:${b.색}"><div class="cl">${b.이름}</div>
    <div class="card2"><div class="lc" data-tf="${b.p}"><div class="cmsg">차트 불러오는 중…</div></div>
    <div class="clg">${봉이평[b.p].map(n => `<span style="--c:${이평색[n]}">${n}</span>`).join("")}<span style="--c:rgba(224,50,43,.55)">거래량</span></div></div></div>`;
  // 서버 없이 파일로 열었거나 차트 라이브러리를 못 받으면 예전처럼 네이버 차트 이미지
  const 주소 = `https://ssl.pstatic.net/imgfinance/chart/item/candle/${b.p}/${code}.png?t=${Date.now()}`;
  return `<div class="ch" style="--k:${b.색}"><div class="cl">${b.이름}</div>
    <div class="card2"><div class="cw"><img src="${주소}" alt="${b.이름}" draggable="false"><div class="cx"></div><div class="cy"></div></div></div></div>`;
}
/* 캔들 한 칸 폭을 '정수 픽셀'로 맞춤 (괴리율 대시보드와 같은 방법)
   5.6픽셀처럼 소수면 캔들 간격이 5·6픽셀로 번갈아 찍히고 몸통 두께도 1픽셀씩 달라져 들쭉날쭉해 보임.
   · 휠·드래그로 직접 움직이기 전: '최근 N개가 꽉 차게'에 가장 가까운 정수 폭 (크기가 바뀌면 다시 계산, 오른쪽 끝 = 최근 봉)
   · 직접 움직인 뒤: 멈추면 정수로 맞춤 (확대 중이면 올림, 축소 중이면 내림, 크기만 바뀌면 가까운 쪽)
   배율은 차트가 실제로 그리는 캔버스 픽셀 ÷ 화면 크기 (윈도우 배율 125%면 1.25) */
function 정수폭맞추기(c, el, N){
  const ts=c.timeScale();
  let 맞춘폭=0,대기=null,직접=false;
  el.addEventListener('wheel',()=>{직접=true;},{passive:true});
  el.addEventListener('pointerdown',()=>{직접=true;});
  const 맞추기=()=>{
    if(!el.isConnected)return;
    const cv=el.querySelector('canvas'),cw=cv&&parseFloat(cv.style.width);
    const k=cv&&cw?cv.width/cw:(window.devicePixelRatio||1),W=ts.width();
    if(!W)return;
    if(!직접){
      const t=Math.max(1,Math.round(W/(N+1)*k));
      if(t!==맞춘폭||Math.abs(ts.options().barSpacing*k-t)>1e-3){맞춘폭=t;ts.applyOptions({barSpacing:t/k});}
      ts.scrollToPosition(1,false);
      return;
    }
    const raw=ts.options().barSpacing*k;
    if(Math.abs(raw-Math.round(raw))<1e-3){맞춘폭=Math.round(raw);return;}
    let t=!맞춘폭||Math.abs(raw-맞춘폭)<0.5?Math.round(raw):(raw>맞춘폭?Math.ceil(raw):Math.floor(raw));
    t=Math.max(1,t);맞춘폭=t;
    ts.applyOptions({barSpacing:t/k});
  };
  맞추기();
  const 예약=()=>{clearTimeout(대기);대기=setTimeout(맞추기,120);};
  ts.subscribeVisibleLogicalRangeChange(예약);
  try{const ro=new ResizeObserver(예약);ro.observe(el);const cv0=el.querySelector('canvas');if(cv0)ro.observe(cv0);}catch(e){}
}
async function 차트그리기(el, code, tf, 요청) {
  const 키 = code + "|" + tf;
  let 봉들 = 봉저장[키];
  if (!봉들 && !서버있음) {
    const 있음 = await 파일봉(code);
    if (요청 !== 차트요청 || !el.isConnected) return;
    봉들 = 봉저장[키];
    if (!봉들) return 이미지로(el, code, tf, 있음 ? "저장된 차트 시세가 없어 네이버 이미지로 보여요"
      : "이 종목은 저장된 차트 시세가 없어 네이버 이미지로 보여요 (pick_charts 폴더가 pick_result.html 옆에 있어야 해요)");
  }
  if (!봉들) {
    let res;
    try { res = await (await fetch(`/api/chart?code=${code}&tf=${tf}`)).json(); }
    catch (e) { res = { error: "서버 연결 끊김 (펀더멘탈.bat 실행 창 확인)" }; }
    if (요청 !== 차트요청) return;
    if (res.error || !res.bars || !res.bars.length) { el.innerHTML = `<div class="cmsg">차트를 불러오지 못했어요: ${res.error || "데이터 없음"}</div>`; return; }
    봉들 = 봉저장[키] = res.bars;
  }
  if (요청 !== 차트요청 || !el.isConnected) return;
  el.innerHTML = "";
  const LC = LightweightCharts, 하나 = 차트모드 !== "compare";
  const t = 봉들.map(b => b[0]), cl = 봉들.map(b => b[4]);
  const 빨 = { color: "#ff1f1f", width: 1, style: 0, labelBackgroundColor: "#ff1f1f" };
  const c = LC.createChart(el, { autoSize: true, layout: { background: { color: "#fff" }, textColor: "#333", fontSize: 11, attributionLogo: false },
    grid: { vertLines: { color: "#f1f1f1" }, horzLines: { color: "#f1f1f1" } },
    rightPriceScale: { borderColor: "#ddd", scaleMargins: { top: 0.06, bottom: 0.04 } },
    timeScale: { borderColor: "#ddd" }, crosshair: { mode: 0, vertLine: 빨, horzLine: 빨 },
    localization: { priceFormatter: p => Math.round(p).toLocaleString("ko-KR"), timeFormatter: 날짜글 } });
  차트들.push(c);
  const cs = c.addSeries(LC.CandlestickSeries, { upColor: "#e0322b", downColor: "#1f5fd6", borderUpColor: "#e0322b", borderDownColor: "#1f5fd6", wickUpColor: "#e0322b", wickDownColor: "#1f5fd6" });
  cs.setData(봉들.map(b => ({ time: b[0], open: b[1], high: b[2], low: b[3], close: b[4] })));
  봉이평[tf].forEach(n => {
    if (봉들.length < n) return;          // 상장 기간이 짧아 못 그리는 이평선은 건너뜀
    const ls = c.addSeries(LC.LineSeries, { color: 이평색[n], lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
    ls.setData(이평선(t, cl, n));
  });
  const vs = c.addSeries(LC.HistogramSeries, { priceFormat: { type: "volume" }, priceLineVisible: false, lastValueVisible: false }, 1);
  try { c.panes()[1].setHeight(하나 ? 110 : 55); } catch (e) {}   // 3분할(6:4)은 높이가 낮아서 거래량 칸을 줄임
  vs.setData(봉들.map(b => ({ time: b[0], value: b[5], color: b[4] >= b[1] ? "rgba(224,50,43,.55)" : "rgba(31,95,214,.55)" })));
  // 최고·최저 표시: 지금 보이는 구간의 최고가(빨강)·최저가(파랑) + 보이는 마지막 캔들 종가가 거기서 몇 % (휠·드래그로 보이는 구간이 바뀌면 다시 계산)
  // 봉 옆에 붙이고, 차트 끝에 가까우면 반대쪽으로 붙여서 글씨가 잘리지 않게 함
  const 고저칸 = [0, 1].map(() => { const d = document.createElement("div"); d.className = "hlm"; el.appendChild(d); return d; });
  const 고저 = () => {
    const rg = c.timeScale().getVisibleLogicalRange();
    if (!rg || !el.isConnected) { 고저칸.forEach(d => d.style.display = "none"); return; }
    const a = Math.max(0, Math.ceil(rg.from)), z = Math.min(봉들.length - 1, Math.floor(rg.to));
    if (z < a) { 고저칸.forEach(d => d.style.display = "none"); return; }
    let h = a, l = a;
    for (let i = a; i <= z; i++) { if (봉들[i][2] > 봉들[h][2]) h = i; if (봉들[i][3] < 봉들[l][3]) l = i; }
    const 끝 = 봉들[z][4], W = c.timeScale().width(),   /* 기준 = 화면에 보이는 마지막 캔들의 종가 */ 원_ = v => Math.round(v).toLocaleString("ko-KR");
    const 날 = s => tf === "month" ? s.slice(0, 4) + "/" + s.slice(5, 7) : tf === "week" ? s.slice(2, 4) + "/" + s.slice(5, 7) + "/" + s.slice(8, 10) : s.slice(5, 7) + "/" + s.slice(8, 10);
    [[h, 봉들[h][2], "최고", "#e0322b"], [l, 봉들[l][3], "최저", "#1f5fd6"]].forEach(([i, p, 이름, 색], k) => {
      const d = 고저칸[k], xx = c.timeScale().logicalToCoordinate(i), yy = cs.priceToCoordinate(p);
      if (xx == null || yy == null) { d.style.display = "none"; return; }
      const 글 = `${이름} ${원_(p)} (${(끝 / p * 100 - 100).toFixed(2)}%, ${날(봉들[i][0])})`;
      d.style.color = 색; d.style.display = "block"; d.textContent = "← " + 글;
      let 오른 = xx < W / 2; const w = d.offsetWidth;
      if (오른 && xx + 4 + w > W) 오른 = false; if (!오른 && xx - 4 - w < 0) 오른 = true;
      d.textContent = 오른 ? "← " + 글 : 글 + " →";
      d.style.left = (오른 ? xx + 3 : xx - 3 - d.offsetWidth) + "px"; d.style.top = Math.max(2, yy - 7) + "px";
    });
  };
  const 고저다시 = () => requestAnimationFrame(고저);
  c.timeScale().subscribeVisibleLogicalRangeChange(고저다시);
  try { new ResizeObserver(고저다시).observe(el); } catch (e) {}
  c.timeScale().setVisibleLogicalRange({ from: Math.max(0, 봉들.length - (하나 ? 처음봉수.one : 처음봉수.compare)), to: 봉들.length + 1 });
  정수폭맞추기(c, el, Math.min(봉들.length, 하나 ? 처음봉수.one : 처음봉수.compare));   // 캔들 두께·간격을 고르게
  고저다시();
  // 십자선을 댄 봉의 날짜·시가·고가·저가·종가 (왼쪽 위 상자)
  const 상자 = document.createElement("div"); 상자.className = "ohlc"; el.appendChild(상자);
  const 원 = v => Math.round(v).toLocaleString("ko-KR");
  c.subscribeCrosshairMove(p => {
    const i = p && p.point && p.logical != null ? Math.round(p.logical) : -1;
    const b = 봉들[i];
    if (!b) { 상자.style.display = "none"; return; }
    const 전 = i > 0 ? 봉들[i - 1][4] : null, 률 = 전 ? (b[4] / 전 - 1) * 100 : null;
    const k = 률 > 0 ? "u" : 률 < 0 ? "d" : "";
    상자.innerHTML = `<b>${날짜글(b[0])}</b><em>시</em>${원(b[1])}<em>고</em><span class="u">${원(b[2])}</span><em>저</em><span class="d">${원(b[3])}</span>` +
      `<em>종</em><span class="${k}">${원(b[4])}${률 == null ? "" : ` (${률 > 0 ? "+" : ""}${률.toFixed(2)}%)`}</span><em>거래량</em>${원(b[5])}`;
    상자.style.display = "block";
  });
}
function 차트영역(code) {
  const 보일 = 차트모드 === "compare" ? 봉 : 봉.filter(b => b.p === 차트모드);
  return `<div class="ctabs">
      <button class="ctab ${차트모드 === "compare" ? "on" : ""}" style="--k:#58a6ff" data-m="compare">📊 3분할 비교</button>
      <span class="sepv"></span>
      ${봉.map(b => `<button class="ctab ${차트모드 === b.p ? "on" : ""}" style="--k:${b.색}" data-m="${b.p}">${b.이름}</button>`).join("")}
    </div>
    <div class="charts ${차트모드 === "compare" ? "" : "one"}">${보일.map(b => 차트(code, b)).join("")}</div>`;
}
function 차트붙이기(md, code) {
  const 자리 = md.querySelector("#chartArea");
  차트정리();
  const 요청 = ++차트요청;
  자리.innerHTML = 차트영역(code);
  자리.querySelectorAll(".ctab").forEach(b => b.onclick = () => { 차트모드 = b.dataset.m; 차트붙이기(md, code); });
  자리.querySelectorAll(".lc").forEach(el => 차트그리기(el, code, el.dataset.tf, 요청));
  십자선(자리);
}

function 십자선(box) {
  box.querySelectorAll(".cw").forEach(w => {
    const x = w.querySelector(".cx"), y = w.querySelector(".cy");
    const 움직 = e => {
      const r = w.getBoundingClientRect();
      const px = Math.min(Math.max(e.clientX - r.left, 0), r.width), py = Math.min(Math.max(e.clientY - r.top, 0), r.height);
      y.style.left = px + "px"; x.style.top = py + "px"; w.classList.add("on");
    };
    w.addEventListener("mousemove", 움직);
    w.addEventListener("mouseleave", () => w.classList.remove("on"));
    w.addEventListener("touchmove", e => { 움직(e.touches[0]); e.preventDefault(); }, { passive: false });
  });
}

// 외인·기관 매수평균·매도평균 (미래에셋 HTS [0227]과 같은 뜻: 기간 매수금액 ÷ 매수수량). 괄호 = 현재가가 평균가보다 몇 % 위/아래
function 평균단가표(s) {
  const f = s.flow;
  if (!f || !("외매수5" in f)) return "";
  const 셀 = 키 => {
    const v = f[키];
    if (v == null) return `<td class="zero">-</td>`;
    const 차 = s.price ? (s.price / v - 1) * 100 : null;
    return `<td>${fmt(v)}<small class="${차 > 0 ? "up" : 차 < 0 ? "dn" : "zero"}">${차 == null ? "" : (차 > 0 ? "+" : "") + 차.toFixed(1) + "%"}</small></td>`;
  };
  const 줄 = (이름, 키) => `<tr><th>${이름}</th>${셀(키 + 5)}${셀(키 + 10)}${셀(키 + 20)}</tr>`;
  // 순매수 추정평균가: 기간 합계가 순매도면 '순매도' 표시. 기간 주가 범위를 벗어나면(매수·매도가 거의 상쇄) 흐리게
  const 순셀 = (누, n) => {
    const v = f[누 + "순평" + n], 량 = f[누 + "순량" + n], 금 = f[누 + n];
    if (v == null) return `<td class="zero">-</td>`;
    const 밖 = f["가저" + n] != null && (v < f["가저" + n] * 0.97 || v > f["가고" + n] * 1.03);
    const 차 = s.price ? (s.price / v - 1) * 100 : null;
    const 설명 = `${n}일 ${량 < 0 ? "순매도" : "순매수"} ${Math.abs(Math.round(량 || 0)).toLocaleString("ko-KR")}주` +
      (금 == null ? "" : ` · ${Math.abs(Math.round(금)).toLocaleString("ko-KR")}억원`) +
      (밖 ? " · 매수·매도가 거의 상쇄돼 기간 주가 범위를 벗어난 값이라 참고하기 어려워요" : "");
    return `<td class="${밖 ? "odd" : ""}" title="${설명}">${량 < 0 ? '<em class="sd">순매도</em>' : ""}${밖 ? "※" : ""}${fmt(v)}<small class="${차 > 0 ? "up" : 차 < 0 ? "dn" : "zero"}">${차 == null ? "" : (차 > 0 ? "+" : "") + 차.toFixed(1) + "%"}</small></td>`;
  };
  const 순줄 = (이름, 누) => `<tr class="net"><th>${이름}</th>${순셀(누, 5)}${순셀(누, 10)}${순셀(누, 20)}</tr>`;
  const 있음 = "외순평5" in f;
  if (!있음) return "";
  return `<table class="avg"><tr><th>추정평균가</th><th>5일</th><th>10일</th><th>20일</th></tr>
    ${순줄("외인 순매수", "외")}
    ${순줄("기관 순매수", "기")}</table>
    <div class="avgn">순매수 = 순매수금액 ÷ 순매수수량 (키움 방식, 합계가 순매도면 '순매도') · ※ = 매수·매도가 거의 상쇄돼 주가 범위를 벗어난 값 · KRX+NXT 수량 × 그날 평균 체결가로 추정 · %는 현재가가 평균가보다 위(빨강)/아래(파랑)</div>`;
}

// 기업현황 글의 'N분기 누적'은 1월~N분기를 더한 값이라 아래 분기 그래프(분기 하나씩)와 달라 보임
// → 그래프에 쓴 숫자로 누적 증가율을 직접 계산해서 나란히 보여줌
// 작년 같은 기간은 분기 값이 있으면 그대로 더하고, 없으면 '작년 연간 − 남은 분기'로 계산
function 누적확인(s) {
  const 글 = ((s.biz && s.biz.내용) || []).join(" ");
  const m = /(20\d\d)년\s*([1-4])분기\s*누적/.exec(글);
  if (!m) return "";
  const 해 = m[1], N = +m[2];
  const 분기 = (y, q) => (s.qfin || []).find(x => !x.e && x.ym === `${y}${String(q * 3).padStart(2, "0")}`);
  const 연간 = y => (s.fin || []).find(x => !x.e && x.y === String(y));
  const 합 = (y, 키) => {
    let t = 0;
    for (let q = 1; q <= N; q++) { const x = 분기(y, q); if (!x || x[키] == null) return null; t += x[키]; }
    return t;
  };
  const 작년합 = 키 => {
    const 바로 = 합(+해 - 1, 키); if (바로 != null) return 바로;
    const a = 연간(+해 - 1); if (!a || a[키] == null) return null;
    let t = a[키];
    for (let q = N + 1; q <= 4; q++) { const x = 분기(+해 - 1, q); if (!x || x[키] == null) return null; t -= x[키]; }
    return t;
  };
  const 줄 = [["매출액", "rev"], ["영업이익", "op"]].map(([이름, 키]) => {
    const 올 = 합(+해, 키), 작 = 작년합(키);
    if (올 == null || 작 == null) return `${이름} 계산 불가(분기 자료 부족)`;
    const [증, 색] = 증감글(올, 작);
    return `${이름} ${억단위(작)} → ${억단위(올)} <b style="color:${색}">${증}</b>`;
  });
  return `<div class="bizl" style="color:var(--sub)">※ 위 글의 '${N}분기 누적'은 ${해}년 1~${N}분기 합계를 작년 같은 기간과 비교한 값이에요. 아래 분기 그래프는 분기 하나씩이라 달라 보일 수 있어요.<br>` +
    `그래프 숫자로 계산한 ${해}년 1~${N}분기 누적(억원): ${줄.join(" · ")}</div>`;
}

function 열기(i) {
  현재i = i; const s = 현재목록[i]; if (!s) return;
  if (s.미충족 && !s.받음) return 받아서열기(i, s);
  const f = s.flow;
  const 칸 = (t, v) => `<div><small>${t}</small><b class="${v > 0 ? "up" : v < 0 ? "dn" : "zero"}">${v == null ? "-" : (Math.round(v) > 0 ? "+" : "") + Math.round(v).toLocaleString("ko-KR")}</b></div>`;
  const md = document.getElementById("md");
  md.innerHTML = `
    <div class="mh">
      <h2>${s.name}</h2><span class="code">${s.mkt} · ${s.code}</span>
      <span class="px" id="mpx">${fmt(s.price)}</span>
      <span id="mchg" class="${s.chg > 0 ? "up" : s.chg < 0 ? "dn" : "zero"}">${s.chg == null ? "" : (s.chg > 0 ? "▲ +" : s.chg < 0 ? "▼ " : "") + s.chg.toFixed(2) + "%"}</span>
      <span class="code" id="mcap">시가총액 ${시총(s.cap)} · 거래대금 ${s.tv ? 시총(s.tv) : "-"}</span>
      <span class="sp"></span>
      <button class="ib" id="pv">← 이전</button><span class="code">${i + 1} / ${현재목록.length}</span><button class="ib" id="nx">다음 →</button>
      <a class="ib" target="_blank" href="https://m.stock.naver.com/domestic/stock/${s.code}/total">네이버 증권</a>
      <button class="ib" id="cl">닫기 ✕</button>
    </div>
    <div id="chartArea" style="margin-bottom:16px"></div>
    <div class="info">
      <div class="box"><h4>걸린 조건</h4>${Object.keys(s.hits).sort().map(k =>
        `<div class="hit">${뱃지(k)}<b>${C[k].name}</b><span class="why">${s.hits[k].why}</span></div>`).join("")}</div>
      <div class="box"><h4>수급 (억원${D.flowDate ? ", " + D.flowDate + "까지" : ""}) ${수급태그(f)}</h4>
        ${f ? `<div class="fl">${칸("외인 5일", f["외5"])}${칸("기관 5일", f["기5"])}${칸("외인 20일", f["외20"])}${칸("기관 20일", f["기20"])}</div><div id="avgbox">${평균단가표(s)}</div>` : '<span class="why">수급 자료 없음</span>'}</div>
      <div class="box"><h4>PEG <span style="color:var(--dim)">(PER ÷ EPS 증가율)</span></h4>${PEG칸(s.peg)}</div>
    </div>
    <div class="box bizbox"><h4>기업현황 <span style="color:var(--dim)">(FnGuide Business Summary${s.biz && s.biz.날짜 ? ", " + s.biz.날짜 + " 기준" : ""})</span></h4>
      ${s.biz ? (s.biz.제목 ? `<div class="bizt">${s.biz.제목}</div>` : "") + s.biz.내용.map(t => `<div class="bizl">${t}</div>`).join("")
               : '<span class="why">기업현황 자료 없음</span>'}
      ${누적확인(s)}
    </div>
    <div class="box tbox"><h4>테마 (네이버 증권, ${s.themes.length}개) · 테마를 누르면 같은 테마 종목만 모아 봐요</h4>
      ${s.themes.length ? s.themes.map(t => `<div class="trow"><span class="tm" data-t="${t[0].replace(/"/g, "&quot;")}">${t[0]}</span><span class="why">${t[1] || ""}</span></div>`).join("") : '<span class="why">등록된 테마 없음</span>'}
    </div>
    ${실적그래프(s)}
`;
  md.querySelector("#cl").onclick = 닫기;
  md.querySelector("#pv").onclick = () => 열기((현재i - 1 + 현재목록.length) % 현재목록.length);
  md.querySelector("#nx").onclick = () => 열기((현재i + 1) % 현재목록.length);
  차트붙이기(md, s.code);
  md.querySelectorAll(".tbox .tm[data-t]").forEach(c => c.onclick = () => 테마검색(c.dataset.t));
  document.getElementById("ov").classList.add("on");
  document.body.style.overflow = "hidden";
}
function 받아서열기(i, s) {
  const md = document.getElementById("md");
  const 머리줄 = 글 => `<div class="mh"><h2>${s.name}</h2><span class="code">${s.mkt} · ${s.code}</span><span class="sp"></span>
      <a class="ib" target="_blank" href="https://m.stock.naver.com/domestic/stock/${s.code}/total">네이버 증권</a>
      <button class="ib" id="cl">닫기 ✕</button></div><div class="empty">${글}</div>`;
  const 보이기 = 글 => {
    md.innerHTML = 머리줄(글); md.querySelector("#cl").onclick = 닫기;
    document.getElementById("ov").classList.add("on"); document.body.style.overflow = "hidden";
  };
  if (!서버있음) return 보이기("이 화면을 파일로 직접 열어서 자료를 받을 수 없어요.<br>펀더멘탈.bat로 실행하고, 실행 창을 켜 둔 채로 보면 받아 와요.");
  보이기("자료 받는 중… (실적·추정치·현금흐름·수급·테마·기업현황, 몇 초 걸려요)");
  fetch("/api/stock?code=" + s.code).then(r => { if (!r.ok) throw 0; return r.json(); }).then(d => {
    Object.assign(s, d, { 받음: true });
    그리기();
    if (현재i === i) { const j = 현재목록.indexOf(s); 열기(j >= 0 ? j : i); }
  }).catch(() => 보이기("자료를 받지 못했어요. 펀더멘탈.bat 실행 창이 닫혔는지 확인해 주세요."));
}
function 닫기() { 차트요청++; 차트정리(); document.getElementById("ov").classList.remove("on"); document.body.style.overflow = ""; 현재i = -1; }

document.getElementById("ov").addEventListener("click", e => { if (e.target.id === "ov") 닫기(); });
document.addEventListener("keydown", e => {
  if (현재i < 0) return;
  if (e.key === "Escape") 닫기();
  if (e.key === "ArrowLeft") 열기((현재i - 1 + 현재목록.length) % 현재목록.length);
  if (e.key === "ArrowRight") 열기((현재i + 1) % 현재목록.length);
});
// 동시수급 버튼: 각각 따로 켜고 끔 (둘 다 켜면 두 조건 모두 맞는 종목만)
document.querySelectorAll(".fbtn").forEach(b => b.onclick = () => {
  // 누를 때마다 0 제자리(↕) → 1 내림차순(↓) → 2 오름차순(↑) → 0
  const 오 = b.dataset.v === "both5" ? "5" : "20";
  const 새 = ((오 === "5" ? 수급5 : 수급20) + 1) % 3;
  if (오 === "5") 수급5 = 새; else 수급20 = 새;
  if (새) { 수급정렬 = 오; 정렬 = ""; 열방향 = 1; 열머리표시(); }
  else if (수급정렬 === 오) 수급정렬 = 수급5 ? "5" : 수급20 ? "20" : "";
  수급버튼표시();
  그리기();
});
document.getElementById("qx").addEventListener("mousedown", e => e.preventDefault());
document.getElementById("qx").addEventListener("click", () => {
  const q = document.getElementById("q"); q.value = ""; 검색 = ""; 검색표시(); 그리기(); q.focus();
});
document.getElementById("q").addEventListener("input", e => { 검색 = e.target.value.trim(); 검색표시(); 그리기(); });
document.getElementById("q").addEventListener("keydown", e => {
  if (e.key === "Enter" && 현재목록.length) 열기(0);
  if (e.key === "Escape") { e.target.value = ""; 검색 = ""; 검색표시(); 그리기(); }
});
function 수급버튼표시() {
  document.querySelectorAll(".fbtn").forEach(b => {
    const v = b.dataset.v === "both5" ? 수급5 : 수급20;
    b.classList.toggle("on", v > 0); b.classList.toggle("asc", v === 2);
    b.querySelector("i").textContent = v === 1 ? "↓" : v === 2 ? "↑" : "↕";
  });
}
function 검색표시() {
  const 안내 = document.getElementById("sortInfo");
  if (검색) 안내.textContent = "검색 중: 조건 종목 + 코스피·코스닥 전체에서 찾아요 (Enter=첫 종목 열기, Esc=지우기)";
  else 열머리표시();
}

// 조건 숫자 버튼에 마우스를 대면 근거 보여주기
const 팁 = document.getElementById("tip");
document.addEventListener("mouseover", e => {
  const b = e.target.closest(".tip"); if (!b) return;
  const [제목, 내용] = b.dataset.tip.split("|");
  팁.innerHTML = `<b style="color:${getComputedStyle(b).color}">${제목}</b>${내용}`;
  팁.style.display = "block";
  const r = b.getBoundingClientRect(), w = 팁.offsetWidth;
  팁.style.left = Math.min(r.left, innerWidth - w - 10) + "px";
  팁.style.top = (r.bottom + 6 + 팁.offsetHeight > innerHeight ? r.top - 팁.offsetHeight - 6 : r.bottom + 6) + "px";
});
document.addEventListener("mouseout", e => { if (e.target.closest(".tip")) 팁.style.display = "none"; });

// 열 제목을 누르면 정렬: 1번째 큰 순(▼) → 2번째 작은 순(▲) → 3번째 기본 순서
document.querySelectorAll("th.srt").forEach(h => h.onclick = () => {
  const 키 = "col:" + h.dataset.c;
  수급정렬 = "";
  if (정렬 !== 키) { 정렬 = 키; 열방향 = 1; }
  else if (열방향 === 1) 열방향 = -1;
  else { 정렬 = ""; 열방향 = 1; }
  열머리표시(); 그리기();
});
function 열머리표시() {
  document.querySelectorAll("th.srt").forEach(h => {
    const 켜짐 = 정렬 === "col:" + h.dataset.c;
    h.classList.toggle("on", 켜짐); h.classList.toggle("asc", 켜짐 && 열방향 < 0);
  });
  document.getElementById("sortInfo").textContent = 정렬 ? "" : "열 제목을 누르면 정렬돼요";
}

// 실시간 새로고침: PC 서버(펀더멘탈.bat)로 열었을 때 몇 초마다 현재가·등락·시가총액·거래대금을 새로 받아 표를 고침
// (실적·추정치·수급은 하루 단위 자료라 그대로이고, 새로 받으려면 프로그램을 다시 실행해야 해요)
let 실시간 = 서버있음, 받는중 = false;
const 종목찾기 = new Map([...D.stocks, ...나머지].map(s => [s.code, s]));
function 실시간표시(글) {
  const b = document.getElementById("live");
  b.classList.toggle("on", 실시간);
  b.querySelector("span").textContent = 실시간 ? `실시간 ${D.live || 10}초` : "실시간 멈춤";
  if (글 != null) document.getElementById("liveInfo").textContent = 글;
}
function 시세받기() {
  if (!실시간 || 받는중 || document.hidden) return;
  const 코드들 = new Set(D.stocks.map(s => s.code));
  현재목록.slice(0, 300).forEach(s => 코드들.add(s.code));
  if (현재i >= 0 && 현재목록[현재i]) 코드들.add(현재목록[현재i].code);
  받는중 = true;
  fetch("/api/live?codes=" + [...코드들].join(",")).then(r => { if (!r.ok) throw 0; return r.json(); }).then(q => {
    const 바뀐 = new Set();
    let 시각 = "";
    for (const [code, v] of Object.entries(q)) {
      const s = 종목찾기.get(code); if (!s || v[0] == null) continue;
      if (s.price !== v[0]) 바뀐.add(code);
      s.price = v[0]; s.chg = v[1]; if (v[2] != null) s.cap = v[2]; if (v[3] != null) s.tv = v[3];
      if (v[4] > 시각) 시각 = v[4];
    }
    const 위 = window.scrollY;
    그리기();
    window.scrollTo(0, 위);
    // 값이 바뀐 줄의 현재가 칸을 잠깐 반짝
    document.querySelectorAll("#rows tr[data-i]").forEach(tr => {
      const s = 현재목록[+tr.dataset.i];
      if (s && 바뀐.has(s.code)) tr.children[2] && tr.children[2].classList.add("flash");
    });
    const s = 현재목록[현재i];
    if (현재i >= 0 && s && document.getElementById("mpx")) {
      document.getElementById("mpx").textContent = fmt(s.price);
      const m = document.getElementById("mchg");
      m.className = s.chg > 0 ? "up" : s.chg < 0 ? "dn" : "zero";
      m.textContent = s.chg == null ? "" : (s.chg > 0 ? "▲ +" : s.chg < 0 ? "▼ " : "") + s.chg.toFixed(2) + "%";
      document.getElementById("mcap").textContent = `시가총액 ${시총(s.cap)} · 거래대금 ${s.tv ? 시총(s.tv) : "-"}`;
      const 평 = document.getElementById("avgbox"); if (평) 평.innerHTML = 평균단가표(s);
    }
    const 지금 = new Date().toTimeString().slice(0, 8);
    실시간표시(`${지금} 받음` + (시각 ? ` (네이버 체결 ${시각})` : ""));
  }).catch(() => 실시간표시("시세를 못 받았어요 · 펀더멘탈.bat 실행 창이 켜져 있는지 확인해 주세요"))
    .finally(() => { 받는중 = false; });
}
document.getElementById("live").onclick = () => {
  if (!서버있음) return 실시간표시("파일로 직접 열어서 실시간이 안 돼요 · 펀더멘탈.bat로 실행해 주세요");
  실시간 = !실시간; 실시간표시(실시간 ? "다시 켜는 중…" : ""); if (실시간) 시세받기();
};
document.addEventListener("visibilitychange", () => { if (!document.hidden) 시세받기(); });
실시간표시(서버있음 ? "" : "파일로 열어서 실시간 꺼짐");
if (서버있음) { setInterval(시세받기, (D.live || 10) * 1000); setTimeout(시세받기, 1500); }

머리(); 열머리표시(); 그리기();
</script>
</body></html>"""


# ============================================================
# PC 화면용 작은 서버: 검색한 종목을 누르면 그 종목 자료를 조건 종목과 똑같이 받아 줌
# ============================================================
서버포트 = 9010
실시간간격초 = 10          # 결과 화면에서 현재가·등락·시총·거래대금을 몇 초마다 새로 받을지


def 실시간시세(코드들):
    """네이버 증권 실시간 시세 → {코드: [현재가, 등락%, 시총(억), 거래대금(억), 시각]}. 100종목씩 나눠 받음"""
    결과 = {}
    for i in range(0, len(코드들), 100):
        묶음 = ",".join(코드들[i:i + 100])
        try:
            d = json.loads(가져오기(f"https://polling.finance.naver.com/api/realtime/domestic/stock/{묶음}", 재시도=1))
        except Exception as e:
            print(f"    실시간 시세 못 받음: {e}")
            continue
        for x in d.get("datas") or []:
            def 값(k, 나눔=1):
                v = 숫자(x.get(k))
                return None if v is None else v / 나눔
            결과[x.get("itemCode")] = [값("closePriceRaw"), 값("fluctuationsRatioRaw"),
                                      값("marketValueFullRaw", 1e8), 값("accumulatedTradingValueRaw", 1e8),
                                      (x.get("localTradedAt") or "")[11:19]]
    return 결과


def 한종목자료(s, 테마지도):
    """조건 종목과 같은 자료를 종목 하나만 받기 (추정치가 없어도 확정 실적·수급·현금흐름은 받음)"""
    코드 = s["코드"]
    def 시도(일):
        try:
            return 일()
        except Exception as e:
            print(f"    {s['이름']} 일부 자료 못 받음: {e}")
            return None
    s["추정"] = 시도(lambda: fn_추정치(코드))
    s["실적"] = 시도(lambda: 네이버_실적(코드))
    s["주가"] = 시도(lambda: 주가흐름(코드, 70)) or []
    s["FCF"] = 시도(lambda: 위즈_FCF(코드)) or []
    s["수급"] = 시도(lambda: 수급(코드))
    s["테마"] = sorted(테마지도.get(코드, []), key=lambda x: ("밸류업" in x[0], x[0]))
    s["분기"] = 시도(lambda: 분기실적(코드)) or []
    s["월별"] = 시도(lambda: 월별추정(코드, s.get("추정"))) or {}
    s["FCF분기"] = 시도(lambda: 위즈_FCF(코드, "Q")) or []
    s["개요"] = 시도(lambda: 기업개요(코드))
    d = 화면자료(s)
    d["hits"] = {k: {"why": 설명, "rank": None} for k, (설명, _) in 조건검사(s).items()}
    return d


차트폴더 = "pick_charts"


def 차트파일_저장(코드들, 폴더=차트폴더):
    """조건 종목의 일봉·주봉·월봉 시세를 pick_charts/종목코드.js 로 저장.
    결과 화면을 파일로 직접 열어도(서버 없이) TradingView 차트를 그릴 수 있게 함.
    (브라우저는 파일로 연 화면에서 네이버 시세를 직접 받지 못하지만, 옆 폴더의 .js 파일은 읽을 수 있음)"""
    os.makedirs(폴더, exist_ok=True)
    for 이름 in os.listdir(폴더):                 # 지난번 실행 때 저장한 파일은 지움
        if 이름.endswith(".js"):
            try:
                os.remove(os.path.join(폴더, 이름))
            except OSError:
                pass
    정수 = lambda v: int(v) if float(v).is_integer() else v
    완료, 실패 = [0], []
    print(f"  차트 시세 저장 중 ({len(코드들)}종목, 파일로 열어도 차트가 나오게)...", flush=True)

    def 하나(코드):
        try:
            d = {tf: [[b[0]] + [정수(x) for x in b[1:]] for b in 차트봉(코드, tf)] for tf in ("day", "week", "month")}
            글 = json.dumps(d, separators=(",", ":"))
            with open(os.path.join(폴더, f"{코드}.js"), "w", encoding="utf-8") as f:
                f.write(f'차트자료받음("{코드}",{글});')
        except Exception as e:
            실패.append(코드)
        완료[0] += 1
        if 완료[0] % 50 == 0 or 완료[0] == len(코드들):
            print(f"  차트 시세 {완료[0]}/{len(코드들)}", flush=True)

    with ThreadPoolExecutor(6) as ex:
        list(ex.map(하나, 코드들))
    if 실패:
        print(f"  !! 차트 시세 {len(실패)}종목은 못 받았어요 (그 종목은 네이버 차트 이미지로 보여요): {', '.join(실패[:5])}")


def 화면서버(파일, 전체, 테마지도):
    import webbrowser, threading
    from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
    종목표 = {x["코드"]: x for x in 전체}
    저장 = {}
    잠금 = threading.Lock()

    class 처리(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def 보내기(self, 코드값, 내용, 종류):
            self.send_response(코드값)
            self.send_header("Content-Type", 종류)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(내용)

        def do_GET(self):
            주소 = urllib.parse.urlparse(self.path)
            if 주소.path in ("/", "/pick_result.html"):
                with open(파일, "rb") as f:
                    return self.보내기(200, f.read(), "text/html; charset=utf-8")
            if 주소.path == "/api/live":
                코드들 = [c for c in (urllib.parse.parse_qs(주소.query).get("codes") or [""])[0].split(",")
                         if re.fullmatch(r"[0-9A-Z]{6}", c)][:2000]
                return self.보내기(200, json.dumps(실시간시세(코드들)).encode("utf-8"), "application/json; charset=utf-8")
            if 주소.path == "/api/chart":
                q = urllib.parse.parse_qs(주소.query)
                코드 = (q.get("code") or [""])[0]
                봉종류 = (q.get("tf") or [""])[0]
                if not re.fullmatch(r"[0-9A-Z]{6}", 코드) or 봉종류 not in ("day", "week", "month"):
                    return self.보내기(400, b'{"error":"bad request"}', "application/json")
                try:
                    d = {"bars": 차트봉(코드, 봉종류)}
                except Exception as e:
                    d = {"error": str(e)}
                return self.보내기(200, json.dumps(d).encode("utf-8"), "application/json; charset=utf-8")
            if 주소.path == "/api/stock":
                코드 = (urllib.parse.parse_qs(주소.query).get("code") or [""])[0]
                if 코드 not in 종목표:
                    return self.보내기(404, b'{"error":"no stock"}', "application/json")
                with 잠금:
                    d = 저장.get(코드)
                if d is None:
                    print(f"  검색 종목 자료 받는 중: {종목표[코드]['이름']}({코드})", flush=True)
                    d = 한종목자료(dict(종목표[코드]), 테마지도)
                    with 잠금:
                        저장[코드] = d
                return self.보내기(200, json.dumps(d, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            self.보내기(404, b"not found", "text/plain")

    서버 = None
    for 포트 in range(서버포트, 서버포트 + 10):
        try:
            서버 = ThreadingHTTPServer(("127.0.0.1", 포트), 처리)
            break
        except OSError:
            continue
    if not 서버:
        print("!! 화면 서버를 열지 못해서 파일로 엽니다 (검색 종목 자료는 못 받아요)")
        webbrowser.open("file:///" + os.path.abspath(파일).replace("\\", "/"))
        return
    주소 = f"http://127.0.0.1:{서버.server_address[1]}/"
    print(f"\n결과 화면: {주소}")
    print("  ※ 이 검은 창을 켜 두어야 검색한 종목의 자료를 받아올 수 있어요. 다 보면 창을 닫으세요.")
    webbrowser.open(주소)
    try:
        서버.serve_forever()
    except KeyboardInterrupt:
        pass


# ============================================================
# 실행
# ============================================================
def main():
    지금 = datetime.now(KST)
    print(f"[{지금:%Y-%m-%d %H:%M}] 펀더멘탈 검사 시작 (거래대금 상위 {검사종목수}종목)")

    전체 = 전체종목_가져오기()
    print(f"  일반주 {len(전체)}종목 확인")
    대상, 방식 = 거래대금상위(전체)
    print(f"  거래대금 상위 {len(대상)}종목 선정 ({방식})")

    완료 = [0]

    def 진행표시(s):
        r = 종목자료(s)
        완료[0] += 1
        if 완료[0] % 20 == 0 or 완료[0] == len(대상):
            print(f"  자료 수집 {완료[0]}/{len(대상)}", flush=True)
        return r

    with ThreadPoolExecutor(4) as ex:
        대상 = list(ex.map(진행표시, 대상))

    추정있음 = [s for s in 대상 if s.get("추정")]
    오류 = [s for s in 대상 if s.get("오류")]
    print(f"  증권사 추정치 있는 종목: {len(추정있음)}  / 오류: {len(오류)}")
    for s in 오류[:5]:
        print(f"    오류 {s['이름']}: {s['오류']}")

    if len(추정있음) == 0:
        raise SystemExit("!! 추정치를 하나도 못 받았습니다. 자료처 접속이 막혔을 수 있어요.")

    결과 = {k: [] for k in 조건이름}
    for s in 추정있음:
        for k, (설명, 점수) in 조건검사(s).items():
            결과[k].append((s, 설명, 점수))
    for k in 결과:
        결과[k].sort(key=lambda x: -x[2])   # 수치가 센 순서

    # 화면 출력
    for k, 목록 in 결과.items():
        print(f"\n[{k} {조건이름[k]}] {len(목록)}종목")
        for s, 설명, _ in 목록:
            print(f"  {s['이름']}({s['코드']}) {설명}")

    if PC모드:
        try:
            테마지도 = 테마_가져오기()
        except Exception as e:
            print(f"!! 테마를 못 받았어요: {e}")
            테마지도 = {}
        for s in 대상:
            # 가나다순, 단 이름에 '밸류업'이 들어간 테마는 맨 뒤로
            s["테마"] = sorted(테마지도.get(s["코드"], []), key=lambda x: ("밸류업" in x[0], x[0]))
        걸린종목 = list({s["코드"]: s for 목록 in 결과.values() for s, _, _ in 목록}.values())
        print(f"  분기 실적·월별 추정치 받는 중 ({len(걸린종목)}종목)...", flush=True)

        def 분기붙이기(s):
            try:
                s["분기"] = 분기실적(s["코드"])
            except Exception:
                s["분기"] = []
            try:
                s["월별"] = 월별추정(s["코드"], s.get("추정"))
            except Exception:
                s["월별"] = {}
            try:
                s["FCF분기"] = 위즈_FCF(s["코드"], "Q")
            except Exception:
                s["FCF분기"] = []
            try:
                s["개요"] = 기업개요(s["코드"])
            except Exception:
                s["개요"] = None
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(분기붙이기, 걸린종목))
        차트파일_저장([s["코드"] for s in 걸린종목])
        파일 = html_저장(결과, 지금, len(대상), len(추정있음), 방식, 전체=전체)
        print(f"\n결과 화면 저장: {파일}")
        화면서버(파일, 전체, 테마지도)
        return

    # 카톡 메시지 만들기
    날짜 = f"{지금:%m/%d}"
    메시지들 = [f"📊 {날짜} 추천주 알림\n거래대금 상위 {len(대상)}종목 중 추정치 있는 {len(추정있음)}종목 검사\n"
              + "\n".join(f"{k} {조건이름[k]}: {len(v)}종목" for k, v in 결과.items())]
    for k, 목록 in 결과.items():
        if not 목록:
            continue
        줄들 = [f"· {s['이름']} {설명}" for s, 설명, _ in 목록[:조건별최대]]
        if len(목록) > 조건별최대:
            줄들.append(f"외 {len(목록) - 조건별최대}종목")
        메시지들 += 메시지_나누기(f"[{k} {조건이름[k]}]", 줄들)

    if 시험모드:
        print("\n===== 카톡으로 갈 내용 (시험 모드라 보내지 않음) =====")
        for m in 메시지들:
            print("-" * 30); print(m)
        return

    토큰 = 액세스토큰_받기()
    if not 토큰:
        raise SystemExit(1)
    for m in 메시지들:
        카카오_보내기(토큰, m)
        time.sleep(0.5)
    print(f"\n카카오톡 {len(메시지들)}개 전송 완료")


if __name__ == "__main__":
    main()
