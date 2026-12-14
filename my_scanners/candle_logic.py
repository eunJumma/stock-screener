# -*- coding: utf-8 -*-
"""
candle_scan.html 의 판정(falling·check·checkAt·render 의 종목 고르기)을 파이썬으로 그대로 옮긴 것.
카톡 알림용 (조건 고정). 웹 화면에서는 원래 자바스크립트가 그대로 돌아서 조건을 바꿔 볼 수 있음.
캔들 = [날짜, 시가, 고가, 저가, 종가, 거래량]
※ 이평 돌파(S.ma)는 기본값이 '끔'이라 여기서는 다루지 않음 — 켜면 오류로 알려 줌
"""

PATTERNS = [("A", "A형", 2), ("B", "B형", 3), ("C", "C형", 4), ("D", "D형", 5), ("E", "E형 잉태", 2),
            ("F", "F형 장대양봉", 1), ("장악", "장악형", 2), ("샛별", "샛별형", 3), ("기아", "상승기아형", 3),
            ("관통", "관통형", 2), ("망치", "망치형", 1), ("역망치", "역망치형", 1), ("역망치위", "역망치+위", 2),
            ("역망치안", "역망치+꼬리 안", 2), ("집게", "집게바닥", 2), ("적삼병", "적삼병", 3), ("삼선", "삼선전환", 4)]
NAME = {k: t for k, t, _ in PATTERNS}


def _gt0(*xs):
    return all(x is not None and x > 0 for x in xs)


def falling(c, end, S):
    if end - S["look"] + 1 < 0:
        return False
    hi = float("-inf")
    for j in range(end - S["look"] + 1, end + 1):
        if not (c[j][2] > 0):
            return False
        hi = max(hi, c[j][2])
    return (c[end][4] / hi - 1) * 100 <= -S["drop"]


def check(c, S):
    if S["which"] != "recent":
        return check_at(c, len(c) - 1 if S["which"] == "now" else len(c) - 2, S)
    sig = []
    i = len(c) - 1
    while i >= max(2, len(c) - S["rn"]):
        r = check_at(c, i, S)
        if r:
            sig.append(r)
        i -= 1
    if not sig:
        return None
    return dict(sig[0], 신호=sig)


def check_at(c, i, S):
    if S.get("ma"):
        raise NotImplementedError("이평 돌파 조건은 파이썬 판정에 없음")
    if i < 2:
        return None
    q, p, k = c[i - 2], c[i - 1], c[i]
    if any(not (x[1] > 0 and x[2] > 0 and x[3] > 0 and x[4] > 0) for x in (q, p, k)):
        return None
    ko, kc = k[1], k[4]
    A = (p[4] < p[1] and abs((ko / p[4] - 1) * 100) <= S["tol"] and kc > p[1] and falling(c, i - 1, S))
    B = (q[4] < q[1] and (kc / q[1] - 1) * 100 >= -S["near"] and (kc / q[1] - 1) * 100 <= S["up"]
         and falling(c, i - 2, S))
    z = c[i - 3] if i >= 3 else None
    C = (z is not None and _gt0(z[1], z[2], z[3], z[4]) and z[4] < z[1]
         and (kc / z[1] - 1) * 100 >= -S["near3"] and (kc / z[1] - 1) * 100 <= S["up3"] and falling(c, i - 3, S))
    z4 = c[i - 4] if i >= 4 else None
    D = (z4 is not None and z is not None and _gt0(z4[1], z4[2], z4[3], z4[4]) and _gt0(z[1], z[2], z[3], z[4])
         and z4[4] < z4[1] and (kc / z4[1] - 1) * 100 >= -S["near4"] and (kc / z4[1] - 1) * 100 <= S["up4"]
         and falling(c, i - 4, S))
    몸합 = 량합 = 0.0
    개수 = 0
    for j in range(max(0, i - 20), i):
        x = c[j]
        if x[1] > 0 and x[4] > 0:
            몸합 += abs(x[4] - x[1]); 량합 += x[5]; 개수 += 1
    평균몸통 = 몸합 / 개수 if 개수 else 0
    평균량 = 량합 / 개수 if 개수 else 0
    몸 = lambda x: abs(x[4] - x[1])
    양 = lambda x: x[4] > x[1]
    음 = lambda x: x[4] < x[1]
    폭 = lambda x: x[2] - x[3]
    위꼬리 = lambda x: x[2] - max(x[1], x[4])
    아래꼬리 = lambda x: min(x[1], x[4]) - x[3]
    도지 = lambda x: 폭(x) > 0 and 몸(x) <= 폭(x) * 0.1
    긴음봉 = lambda x: 음(x) and 몸(x) >= 평균몸통 * S["long"]
    몸위 = lambda x: max(x[1], x[4])
    몸아래 = lambda x: min(x[1], x[4])

    def 짧음(반대, 긴, x):
        길이 = 반대 <= 폭(x) * S["otp"] / 100
        비율 = 반대 <= 긴 * S["otr"] / 100
        return 비율 if int(S["otm"]) == 1 else (길이 and 비율) if int(S["otm"]) == 2 else 길이
    망치모양 = lambda x: (폭(x) > 0 and 아래꼬리(x) >= 몸(x) * S["tail"] and 아래꼬리(x) >= 폭(x) * 0.5
                       and 짧음(위꼬리(x), 아래꼬리(x), x))
    역망치모양 = lambda x: (폭(x) > 0 and 위꼬리(x) >= 몸(x) * S["tail"] and 위꼬리(x) >= 폭(x) * 0.5
                        and 짧음(아래꼬리(x), 위꼬리(x), x))
    E = (개수 >= 10 and 음(p) and 몸(p) >= 평균몸통 * S["ebig"] and (kc >= ko or 도지(k))
         and 몸아래(k) >= p[4] and 몸위(k) <= p[1] and falling(c, i - 1, S))
    F = (개수 >= 10 and kc > ko and (kc - ko) >= 평균몸통 * S["fbig"]
         and (not (S["fvol"] > 0) or k[5] >= 평균량 * S["fvol"]) and falling(c, i - 1, S))
    정석 = int(S["gap"]) == 1
    zok = z is not None and _gt0(z[1], z[2], z[3], z[4])
    여유 = 개수 >= 10
    장악 = (여유 and 긴음봉(p) and 양(k) and ko <= p[4] and kc >= p[1] and 몸(k) > 몸(p) and falling(c, i - 1, S))
    샛별 = (여유 and 긴음봉(q) and 몸(p) <= 몸(q) * 0.3 and (not 정석 or 몸위(p) < q[4])
           and 양(k) and kc >= (q[1] + q[4]) / 2 and falling(c, i - 2, S))
    기아 = (여유 and 긴음봉(q) and 도지(p) and 양(k) and falling(c, i - 2, S)
           and ((p[2] < q[3] and k[3] > p[2]) if 정석 else (몸위(p) < q[4] and ko > 몸위(p))))
    관통 = (여유 and 긴음봉(p) and 양(k) and (not 정석 or ko < p[4])
           and kc > (p[1] + p[4]) / 2 and kc < p[1] and falling(c, i - 1, S))
    망치 = 망치모양(k) and falling(c, i - 1, S)
    역망치 = 역망치모양(k) and falling(c, i - 1, S)
    역망치위 = (양(p) and 역망치모양(p) and falling(c, i - 2, S)
             and (k[3] if int(S["ihup"]) == 1 else 몸아래(k)) >= 몸위(p))
    꼬리아래, 꼬리위 = 몸위(p), p[2]
    if int(S["ihin"]) == 2:
        꼬리안 = k[3] >= 꼬리아래 and k[2] <= 꼬리위
    elif int(S["ihin"]) == 1:
        꼬리안 = 몸아래(k) >= 꼬리아래 and 몸위(k) <= 꼬리위
    else:
        꼬리안 = kc >= 꼬리아래 and kc <= 꼬리위
    역망치안 = 양(p) and 역망치모양(p) and falling(c, i - 2, S) and 꼬리안
    최저 = float("inf")
    for j in range(max(0, i - S["look"]), i - 1):
        if c[j][3] > 0:
            최저 = min(최저, c[j][3])
    집게 = abs(k[3] / p[3] - 1) * 100 <= S["tw"] and min(k[3], p[3]) <= 최저 and falling(c, i - 1, S)
    적삼병 = (zok and 양(q) and 양(p) and 양(k) and p[4] > q[4] and kc > p[4]
            and p[1] >= q[1] and p[1] <= q[4] and ko >= p[1] and ko <= p[4] and falling(c, i - 3, S))
    삼선 = (zok and 음(z) and 음(q) and 음(p) and q[4] < z[4] and p[4] < q[4]
           and 양(k) and ko <= p[4] and kc >= z[1] and falling(c, i - 1, S))
    맞은 = {"A": A, "B": B, "C": C, "D": D, "E": E, "F": F, "장악": 장악, "샛별": 샛별, "기아": 기아, "관통": 관통,
          "망치": 망치, "역망치": 역망치, "역망치위": 역망치위, "역망치안": 역망치안, "집게": 집게, "적삼병": 적삼병, "삼선": 삼선}
    고른 = S["pats"] if S.get("pats") else [k_ for k_, _, _ in PATTERNS]
    if not any(맞은[x] for x in 고른):
        return None
    return dict({"i": i}, **{k_: bool(v) for k_, v in 맞은.items()})


def scan(stocks, S):
    """render()의 종목 고르기 (겹침 보기 포함, 이평 돌파 제외). → 걸린 종목 목록"""
    겹침 = S["tf"].startswith("겹침")
    최소 = int(S["tf"][2:]) if 겹침 else 1
    hits = []
    for s in stocks:
        if s.get("오류"):
            continue
        if s["시가총액"] <= S["mc"]:
            continue
        봉들 = ["일봉", "주봉", "월봉"] if 겹침 else [S["tf"]]
        m = []
        for tf in 봉들:
            c = s.get(tf)
            if not c or len(c) < 3:
                continue
            r = check(c, S)
            if r:
                rs = r.get("신호") or [r]
                pats = [NAME[k] for k, _, _ in PATTERNS if any(z[k] for z in rs)]
                m.append({"tf": tf, "patterns": pats, "dates": [c[z["i"]][0] for z in rs]})
        if len(m) >= 최소:
            hits.append({"code": s["코드"], "name": s["이름"], "market": s["시장"], "price": s["현재가"],
                         "chg": s["등락률"], "cap": s["시가총액"], "amt": s["거래대금"], "themes": s.get("테마", []),
                         "match": m})
    hits.sort(key=lambda h: -(h["amt"] or 0))       # 기본 정렬: 거래대금순 ↓
    return hits
