# 📟 주가 이벤트 텔레그램 알리미

보유 종목과 시장 전체에서 **주가를 크게 흔들 만한 일**이 생기면 텔레그램으로 바로 알려주는 봇이에요.

## 무엇을 알려주나

| 종류 | 내용 | 확인 주기 |
|---|---|---|
| **가격** | 하루 등락률 단계 돌파(예: 4·7·10·15·20%), **몇 분 사이 순간 급변**, VIX 25/30/40 돌파. 프리·정규·애프터장 구분, 레버리지 ETF 등락 같이 표시 | 1분 |
| **뉴스** | 종목별 구글뉴스 + MarketWatch 속보 + 연준 발표 + 관세·수출통제. 제목 키워드로 점수를 매겨 중요한 것만 | 2분 |
| **공시** | SEC 8-K(실적·계약·임원 변동·상장폐지·파산 등), 증자(424B·S-3), 대주주(13D) | 3분 |
| **일정** | FOMC 등 발표 60분·10분 전, 발표 시각 | 30초 |
| **AI (선택)** | 걸러진 뉴스만 AI가 1~10점 판정 + **한국어 한 줄 요약** | – |

알림 등급: 🔴 매우 중요(무음 시간에도 소리) · 🟠 중요 · 🟡 참고(무음)

기본 감시 목록: INTC, IREN(+IRE), AVGO(+AVL), ASTS(+ASTX), 반도체지수 ^SOX(+SOXL/SOXS), S&P·나스닥 선물, VIX, 비트코인, 원/달러 환율 → `config.yaml`에서 바꾸면 돼요.

---

## 시작하기 (10분)

### 1. 설치
Python 3.10 이상이 필요해요.
```bash
cd stock-alert-bot
python -m venv .venv
# 윈도우: .venv\Scripts\activate   /  맥·리눅스: source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 텔레그램 봇 만들기
1. 텔레그램에서 **@BotFather** → `/newbot` → 이름 정하기 → **토큰**을 받아요.
2. 방금 만든 봇과 대화를 열고 아무 말이나 보내요 (예: `hi`).
3. 브라우저에서 `https://api.telegram.org/bot<토큰>/getUpdates` 를 열면 `"chat":{"id":123456789` 가 보여요. 이 숫자가 **채팅 ID**예요.

> 학과 공지 알림봇을 이미 쓰고 있다면 그 토큰·채팅 ID를 그대로 써도 되지만, 알림이 섞이니 봇을 하나 더 만드는 걸 추천해요.

### 3. `.env` 만들기
`.env.example` 을 복사해서 `.env` 로 이름을 바꾸고 토큰, 채팅 ID, `SEC_USER_AGENT`(이름 + 이메일)를 채워요.

### 4. 점검 → 테스트 → 실행
```bash
python bot.py --check   # 텔레그램·야후·뉴스 피드·SEC 연결 확인 (❌ 나오는 피드는 config에서 빼면 돼요)
python bot.py --test    # 샘플 알림 4개가 텔레그램에 오는지 확인
python bot.py           # 실행!
```
처음 실행할 땐 지금 피드에 있는 기사·공시는 '읽음'으로만 처리하고, **그 뒤에 새로 올라오는 것부터** 알려줘요 (알림 폭탄 방지).

---

## 24시간 돌리기

실시간 알리미라 **계속 켜져 있는 컴퓨터**에서 돌려야 의미가 있어요.

**A. 내 윈도우 PC** — 가장 간단
- `run_windows.bat` 더블클릭 (꺼지면 30초 뒤 자동 재시작)
- 부팅 시 자동 실행: `Win+R` → `shell:startup` → 열린 폴더에 `run_windows.bat` 바로가기 넣기
- 미장 시간(밤)에 PC가 절전 모드로 들어가면 멈추니 **전원 옵션 → 절전 '안 함'** 으로

**B. 리눅스 서버 / 오라클 클라우드 무료 VM** — 추천
```bash
git clone <내 저장소> && cd stock-alert-bot
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
nano .env           # 값 채우기
# stock-alert.service 안의 User·경로 수정 후
sudo cp stock-alert.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now stock-alert
journalctl -u stock-alert -f   # 로그 보기
```

**C. GitHub Actions** — 서버가 없을 때 대안
`.github/workflows/alert.yml` 이 5분마다 `--once` 로 돌아요. 다만 GitHub 스케줄은 **5~15분씩 밀리는 일이 잦아** 실시간은 아니고, 텔레그램 명령어도 안 돼요. 저장소 Secrets 에 `.env` 값들을 같은 이름으로 등록하세요. 비공개 저장소는 무료 사용 시간(월 2,000분)을 금방 넘기고, 공개 저장소면 `config.yaml`의 보유 종목이 공개된다는 점도 고려하세요.

---

## 텔레그램 명령어 (A·B 방식에서)

| 명령 | 기능 |
|---|---|
| `/status` | 작동 상태, 소스별 마지막 확인 시각 |
| `/list` | 감시 목록 |
| `/add NVDA` · `/add NVDA "Nvidia" OR NVDA` | 종목 추가 (뒤에 구글뉴스 검색어 지정 가능) |
| `/del NVDA` | 종목 제외 |
| `/price SOXL` | 현재가 조회 |
| `/events` | 2주 내 일정 |
| `/mute 2h` | 2시간 동안 🔴만 받기 (`30m`, `1d`도 가능) |
| `/unmute` | 음소거 해제 |

내 채팅 ID에서 온 명령만 처리해요.

---

## 설정 바꾸기 (`config.yaml`)

- **종목 추가**: `stocks:` 에 `symbol`, `name`, `aliases`(시장 뉴스에서 알아볼 이름), `news_query`, `linked`(레버리지 ETF)
- **알림 민감도**: `price.levels`(등락률 단계), `price.sudden_pct`(순간 급변 기준), 종목별 `levels` 덮어쓰기
- **무음 시간**: `general.quiet_hours` — 기본 `02:00-08:00` KST. 이 시간엔 🔴만 소리가 나요. 미장이 한국 밤이라, 자는 동안 큰 일만 깨우는 설정이에요.
- **뉴스 키워드**: `keywords.critical`(10점), `high`(5점), `ignore`(무시). 종목 뉴스는 5점, 시장 뉴스는 10점 이상이면 알림
- **일정**: `events.list` 에 실적 발표일 등을 직접 추가 (FOMC 2026-12 ~ 2027-11 일정은 넣어뒀어요)
- **AI 필터**: `llm.enabled: true` + `.env`에 API 키. 키워드에 걸린 기사만 보내서 비용이 적게 들어요. 영어 헤드라인을 한국어로 요약해 줘서 체감이 꽤 달라요.

## 알아둘 점

- 가격은 야후 파이낸스(비공식) 1분봉이라 수십 초~1분 정도 늦을 수 있고, 가끔 요청이 막히면 `/status` 와 ⚠️ 경고 메시지로 알려줘요.
- 구글뉴스는 원문 송고 후 몇 분 뒤에 잡히는 경우가 많아요. **순간 급변 알림이 뉴스보다 먼저 오는 게 보통**이에요.
- 진짜 초 단위 속보가 필요하면 Benzinga·Polygon 같은 유료 뉴스 API를 `news.feeds`에 붙이는 방법이 있어요.
- 알림은 판단 보조용이에요. 매매 결정은 직접 확인하고 하세요.

## 파일 구성
```
bot.py               본체
config.yaml          감시 종목·기준·키워드·일정
.env.example         토큰·키 예시 (복사해서 .env)
requirements.txt
run_windows.bat      윈도우 실행
stock-alert.service  리눅스 상시 실행
.github/workflows/alert.yml  GitHub Actions 대안
```
실행하면 `state.db`(보낸 알림 기록)와 `alert.log`(로그)가 생겨요. `state.db`를 지우면 처음 상태로 돌아가요.
