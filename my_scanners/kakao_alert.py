# -*- coding: utf-8 -*-
"""
최종 후보 중 연결 '강' 종목을 카카오톡 '나에게 보내기'로 알림
  python kakao_alert.py          → 스크리닝 후 카톡 발송 (GitHub Actions가 평일 아침 자동 실행)
  python kakao_alert.py --dry    → 카톡 보내지 않고 보낼 내용만 화면에 출력
  python kakao_alert.py --test   → 스크리닝 없이 테스트 메시지 1개만 발송

필요한 환경변수 (GitHub → Settings → Secrets and variables → Actions)
  KAKAO_REST_KEY        카카오 앱 REST API 키
  KAKAO_REFRESH_TOKEN   리프레시 토큰 (kakao_token.py로 발급)
  KAKAO_CLIENT_SECRET   (앱에서 Client Secret을 켠 경우만)
  GH_PAT                (선택) 리프레시 토큰이 갱신될 때 Secret을 자동으로 바꿔 줄 GitHub 토큰
"""
import os, sys, json, subprocess, datetime as dt
import requests

KST = dt.timezone(dt.timedelta(hours=9))
LINK = "https://m.stock.naver.com"
MAX_LEN = 200            # 카카오 기본 텍스트 메시지 최대 글자 수
WEEK = "월화수목금토일"


def pct(v, d=2):
    return "—" if v is None else f"{v * 100:+.{d}f}%"


def eok(v):
    if v is None:
        return "—"
    return f"{v / 10000:+.1f}조" if abs(v) >= 10000 else f"{round(v):+,}억"


# ───────── 카카오 ─────────
def access_token():
    data = {"grant_type": "refresh_token",
            "client_id": os.environ["KAKAO_REST_KEY"],
            "refresh_token": os.environ["KAKAO_REFRESH_TOKEN"]}
    if os.environ.get("KAKAO_CLIENT_SECRET"):
        data["client_secret"] = os.environ["KAKAO_CLIENT_SECRET"]
    r = requests.post("https://kauth.kakao.com/oauth/token", data=data, timeout=15)
    j = r.json()
    if "access_token" not in j:
        raise RuntimeError(f"카카오 토큰 갱신 실패: {j}  → kakao_token.py로 리프레시 토큰을 다시 발급해 주세요.")
    notice = None
    new_rt = j.get("refresh_token")      # 만료 1개월 전부터 새 리프레시 토큰이 같이 옴
    if new_rt:
        notice = save_refresh_token(new_rt)
    return j["access_token"], notice


def save_refresh_token(new_rt):
    """새 리프레시 토큰을 GitHub Secret에 저장. GH_PAT이 없으면 직접 바꾸라는 안내를 돌려줌"""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if os.environ.get("GH_PAT") and repo:
        try:
            subprocess.run(["gh", "secret", "set", "KAKAO_REFRESH_TOKEN", "--repo", repo, "--body", new_rt],
                           env={**os.environ, "GH_TOKEN": os.environ["GH_PAT"]}, check=True, capture_output=True)
            print("새 리프레시 토큰을 GitHub Secret에 자동 저장했어요.")
            return None
        except Exception as e:
            print("Secret 자동 저장 실패:", e)
    print("::warning::카카오 리프레시 토큰이 곧 만료돼요. kakao_token.py로 새로 발급해 KAKAO_REFRESH_TOKEN을 바꿔 주세요.")
    return "⚠️ 카톡 알림 토큰이 한 달 안에 만료돼요. kakao_token.py로 새 토큰을 발급해 GitHub Secret을 바꿔 주세요."


def send(token, text):
    tmpl = {"object_type": "text", "text": text[:MAX_LEN],
            "link": {"web_url": LINK, "mobile_web_url": LINK}}
    r = requests.post("https://kapi.kakao.com/v2/api/talk/memo/default/send",
                      headers={"Authorization": f"Bearer {token}"},
                      data={"template_object": json.dumps(tmpl, ensure_ascii=False)}, timeout=15)
    j = r.json()
    if j.get("result_code") != 0:
        raise RuntimeError(f"카톡 발송 실패: {j}")


def pack(header, blocks):
    """200자 제한에 맞춰 여러 메시지로 나눔"""
    msgs, cur = [], header
    for b in blocks:
        if len(cur) + 2 + len(b) > MAX_LEN - 8:
            msgs.append(cur)
            cur = b
        else:
            cur = cur + "\n\n" + b
    msgs.append(cur)
    if len(msgs) == 1:
        return msgs
    return [f"({i}/{len(msgs)}) {m}" for i, m in enumerate(msgs, 1)]


# ───────── 메시지 만들기 ─────────
def build_messages(P):
    now = dt.datetime.now(KST)
    day = f"{now:%m/%d}({WEEK[now.weekday()]})"
    strong = [r for r in P["rows"] if r["cand"] and r["grade"] == "강"]
    strong.sort(key=lambda r: (-r["theme_ex"], -(r["pure_corr_1y"] or 0)))
    n_all = sum(r["cand"] for r in P["rows"])
    hot = [t for t in P["themes"] if t["ex"] >= P["crit"]["theme_move"]]
    hot_txt = ", ".join(f"{t['theme']} {pct(t['ex'], 1)}" for t in hot[:3]) or "없음"

    header = (f"[미국장 연동] {day}\n"
              f"간밤 S&P500 {pct(P['spx'])} ({P['us_asof']} 마감)\n"
              f"강세 테마: {hot_txt}\n"
              f"최종후보 연결'강' {len(strong)}개 (전체 후보 {n_all}개)")
    if not strong:
        blocks = ["오늘은 연결 '강' 최종후보가 없어요."]
    else:
        blocks = [f"▶ {r['name']} {r['code']}\n"
                  f"{r['theme']} · {r['driver']} {pct(r['us_move'])}\n"
                  f"예상시가 {pct(r['exp_gap'])} · 외+기20일 {eok((r['supply'].get('f20') or 0) + (r['supply'].get('i20') or 0))}"
                  for r in strong]
    age = P["db"].get("age_days")
    if age is not None and age > P.get("db_max_age", 30):
        blocks.append(f"⚠️ 연동 DB가 {age}일 전 자료예요. DB 만들기 작업을 실행해 주세요.")
    return pack(header, blocks)


def main():
    dry, test = "--dry" in sys.argv, "--test" in sys.argv
    if test:
        msgs = ["[미국장 연동] 테스트 메시지예요. 이 메시지가 보이면 카톡 알림 설정이 끝난 거예요."]
    else:
        import link_screener as ls
        P = ls.screen(open_browser=False, write_html=False)
        if P is None:
            raise SystemExit("연동 DB(link_db.csv)가 없어요. DB 만들기 작업을 먼저 실행해 주세요.")
        msgs = build_messages(P)

    if dry:
        for m in msgs:
            print("─" * 30, f"({len(m)}자)"); print(m)
        return
    token, notice = access_token()
    if notice:
        msgs.append(notice)
    for m in msgs:
        send(token, m)
    print(f"카톡 {len(msgs)}개 발송 완료")


if __name__ == "__main__":
    main()
