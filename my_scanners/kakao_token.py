# -*- coding: utf-8 -*-
"""
카카오 '나에게 보내기'용 리프레시 토큰 발급 (처음 한 번, 그리고 토큰 만료 전에 한 번씩)
실행: 이 파일을 더블클릭하거나  python kakao_token.py

준비 (카카오 디벨로퍼스 https://developers.kakao.com → 내 애플리케이션):
  1) 앱 키 → REST API 키 확인
  2) 카카오 로그인 → 활성화 ON, Redirect URI 등록 (예: https://localhost)
  3) 카카오 로그인 → 동의항목 → '카카오톡 메시지 전송(talk_message)' 사용 설정
RSI 알림에 쓰던 카카오 앱을 그대로 써도 돼요.
"""
import urllib.parse, webbrowser
import requests

print("=== 카카오 리프레시 토큰 발급 ===\n")
key = input("REST API 키: ").strip()
redirect = input("Redirect URI (예: https://localhost): ").strip()
secret = input("Client Secret (사용 안 하면 그냥 Enter): ").strip()

url = ("https://kauth.kakao.com/oauth/authorize?"
       + urllib.parse.urlencode({"client_id": key, "redirect_uri": redirect,
                                 "response_type": "code", "scope": "talk_message"}))
print("\n브라우저가 열리면 카카오 로그인 후 '동의하고 계속하기'를 눌러 주세요.")
print("그다음 주소창에 바뀐 주소 전체를 복사해서 아래에 붙여넣어 주세요.")
print("(페이지가 '연결할 수 없음'으로 나와도 정상이에요. 주소만 필요해요.)\n")
print(url, "\n")
webbrowser.open(url)

got = input("바뀐 주소 전체: ").strip()
q = urllib.parse.parse_qs(urllib.parse.urlparse(got).query)
code = q.get("code", [got])[0]

data = {"grant_type": "authorization_code", "client_id": key, "redirect_uri": redirect, "code": code}
if secret:
    data["client_secret"] = secret
j = requests.post("https://kauth.kakao.com/oauth/token", data=data, timeout=15).json()
if "refresh_token" not in j:
    print("\n발급 실패:", j)
    print("REST API 키, Redirect URI(등록한 것과 글자 하나까지 같아야 함), 동의항목을 확인해 주세요.")
else:
    print("\n발급 성공! 아래 값을 GitHub Secret 'KAKAO_REFRESH_TOKEN'에 넣어 주세요.\n")
    print(j["refresh_token"])
    days = j.get("refresh_token_expires_in", 0) // 86400
    print(f"\n(유효기간 약 {days}일)")
input("\nEnter를 누르면 닫혀요.")
