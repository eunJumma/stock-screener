# -*- coding: utf-8 -*-
"""
합친 스크리너 결과를 카카오톡 '나에게 보내기'로 보냅니다.
(카톡 보내는 부분은 us-kr-link-alert 저장소의 kakao_alert.py 를 그대로 가져다 씀)

  python my_scanners/kakao_my.py            → data/*.json 결과를 읽어 카톡 발송
  python my_scanners/kakao_my.py --dry      → 보내지 않고 보낼 내용만 화면에 출력
  python my_scanners/kakao_my.py --test     → 테스트 메시지 1개만 발송
  python my_scanners/kakao_my.py --morning  → 아침 알림 (머리말만 '전날 마감 기준'으로 바뀜)

보내는 내용 (은경 님이 고른 '걸린 종목 전부')
  ① 종목분석기 눌림목 알림 종목 전부
  ② 반전 캔들 (기본 조건: 주봉·0봉 전·17패턴·하락 10봉 15%·시총 3,000억 초과) 종목 전부
  ③ 월봉 이평선 돌파 종목 전부 (새로 올라선 종목 먼저, ★ 표시)
  ④ 스윙존 하늘색 선 터치 종목 전부
  ⑤ 1번 스크리너 '오늘 새로 걸린 종목' (최대 10개)
  ⑥ 여러 스캐너에 겹친 종목 (3곳 이상)

필요한 환경변수: KAKAO_REST_KEY, KAKAO_REFRESH_TOKEN, (KAKAO_CLIENT_SECRET), (GH_PAT), (SITE_URL)
"""
import importlib.util, json, os, sys
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(HERE), "data")
KST = dt.timezone(dt.timedelta(hours=9))
WEEK = "월화수목금토일"

spec = importlib.util.spec_from_file_location("kakao_alert", os.path.join(HERE, "kakao_alert.py"))
K = importlib.util.module_from_spec(spec)
spec.loader.exec_module(K)

MY = [("my_analyzer.json", "종목분석기"), ("my_candle.json", "반전캔들"), ("my_ma.json", "월봉이평"),
      ("my_swing.json", "스윙존")]
TECH = [("box_range.json", "박스권"), ("box_breakout.json", "박스돌파"), ("box_breakout_simple.json", "박스돌파단순"),
        ("pullback.json", "풀백"), ("volume_explosion.json", "거래량폭발"), ("volume_dry_up.json", "거래량급감"),
        ("new_high_52w.json", "52주신고가"), ("near_high_52w.json", "52주근접"), ("ma_convergence.json", "이평수렴"),
        ("bottom_breakout.json", "바닥탈출"), ("fallen_rebound.json", "낙폭과대"),
        ("value_stocks.json", "저평가"), ("ma60w_quality.json", "60주선"), ("magic_formula.json", "마법공식"),
        ("multi_factor.json", "멀티팩터"), ("buffett.json", "버핏"), ("ackman.json", "애크먼"),
        ("lynch.json", "린치"), ("graham.json", "그레이엄")]
OVERLAP_MIN = 3


def load(f):
    try:
        with open(os.path.join(DATA, f), encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return None


def names_block(title, items):
    """'[제목 N] 이름, 이름, …' — 200자를 넘으면 여러 덩어리로"""
    head = f"■ {title} {len(items)}종목"
    if not items:
        return [head + "\n없음"]
    out, cur = [], head + "\n"
    for i, s in enumerate(items):
        add = ("" if cur.endswith("\n") else ", ") + s
        if len(cur) + len(add) > K.MAX_LEN - 16:
            out.append(cur)
            cur = f"■ {title} (이어서)\n" + s
        else:
            cur += add
    out.append(cur)
    return out


def build(morning=False):
    now = dt.datetime.now(KST)
    day = f"{now:%m/%d}({WEEK[now.weekday()]})"
    site = os.environ.get("SITE_URL", "")
    blocks, counts, stale = [], [], []
    seen = {}                                        # 종목코드 → 걸린 스캐너 이름들
    today = now.strftime("%Y-%m-%d")

    for f, label in MY:
        d = load(f)
        if not d:
            blocks += names_block(label + " (결과 없음)", [])
            continue
        upd = (d.get("meta") or {}).get("lastUpdated") or ""
        if upd[:10] != today and not morning:
            stale.append(f"{label} {upd[5:16] or '?'}")
        rows = d.get("data") or []
        for r in rows:
            seen.setdefault(r["ticker"], [r["name"], []])[1].append(label)
        if f == "my_analyzer.json":
            items = [f"{r['name']}({'·'.join(s['label'].replace('기준봉 ', '').replace(' 눌림', '눌림') for s in r['signals'])})"
                     for r in rows]
        elif f == "my_ma.json":
            items = [("★" if r["is_new"] else "") + r["name"] for r in rows]
        elif f == "my_candle.json":
            items = [r["name"] for r in rows]
        else:
            items = [r["name"] for r in rows]
        title = {"my_candle.json": "반전캔들(주봉)", "my_ma.json": "월봉이평 돌파(★새로)"}.get(f, label)
        blocks += names_block(title, items)
        counts.append(f"{label} {len(rows)}")

    for f, label in TECH:
        d = load(f)
        for r in (d or {}).get("data") or []:
            t = r.get("ticker")
            if t:
                seen.setdefault(t, [r.get("name") or t, []])[1].append(label)

    fresh = []
    nh, bb, bs, ve = (load(x) or {} for x in ("new_high_52w.json", "box_breakout.json",
                                              "box_breakout_simple.json", "volume_explosion.json"))
    for s in nh.get("data") or []:
        if s.get("days_since") == 0:
            fresh.append((s["ticker"], s["name"], "신고가"))
    for d in (bb, bs):
        for s in d.get("data") or []:
            if s.get("days_since_breakout") == 0:
                fresh.append((s["ticker"], s["name"], "박스돌파"))
    for s in sorted(ve.get("data") or [], key=lambda x: -(x.get("change_rate") or 0))[:3]:
        fresh.append((s["ticker"], s["name"], "거래량폭발"))
    uniq, got = [], set()
    for t, n, why in fresh:
        if t not in got:
            got.add(t); uniq.append(f"{n}({why})")
    blocks += names_block("1번 오늘 새로 걸린", uniq[:10])

    over = sorted(((v[0], v[1]) for v in seen.values() if len(set(v[1])) >= OVERLAP_MIN),
                  key=lambda x: -len(set(x[1])))
    blocks += names_block(f"{OVERLAP_MIN}곳 이상 겹침", [f"{n}({len(set(l))})" for n, l in over])

    header = (f"[종목 스크리너] {day} {'아침 · 전날 마감 기준' if morning else '장 마감 후'}\n"
              + " · ".join(counts))
    if site:
        header += f"\n{site}"
    if stale:
        blocks.append("⚠️ 오늘 갱신 안 된 결과: " + ", ".join(stale))
    return K.pack(header, blocks)


def main():
    dry, test, morning = "--dry" in sys.argv, "--test" in sys.argv, "--morning" in sys.argv
    msgs = (["[종목 스크리너] 테스트 메시지예요. 이 메시지가 보이면 카톡 알림 설정이 끝난 거예요."]
            if test else build(morning))
    if dry:
        for m in msgs:
            print("─" * 30, f"({len(m)}자)")
            print(m)
        print(f"\n총 {len(msgs)}개 메시지")
        return
    token, notice = K.access_token()
    if notice:
        msgs.append(notice)
    for m in msgs:
        K.send(token, m)
    print(f"카톡 {len(msgs)}개 발송 완료")


if __name__ == "__main__":
    main()
