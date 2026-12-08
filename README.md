# 바이낸스 공지 → 텔레그램 알림

바이낸스 공지(신규상장 / 상장폐지 / 최신 뉴스 / 유지보수)를 60초마다 확인해서
가격에 영향을 줄 수 있는 공지만 텔레그램으로 보냅니다.

| 분류 | 예시 |
|---|---|
| 🚨 상장폐지 | Binance Will Delist GLMR, GNS, HEI, MOVR |
| ⚠️ 모니터링 태그 | Monitoring Tag 추가 |
| ✂️ 주식분할/역분할 | SNXX 1-for-8 Reverse Stock Split |
| 📐 컨트랙트/토큰 조정 | SNXXUSDT Contract Size 조정, 토큰 스왑/머지 |
| 💵 배당 (기본 꺼짐) | bStocks Cash Dividend |
| 🆕 신규상장 | Will List / Will Add / 신규 선물 |

## 설정

1. 텔레그램에서 **@BotFather** → `/newbot` → 봇 토큰 받기
2. `config.json` 의 `telegram_bot_token` 에 토큰 입력
3. 만든 봇에게 아무 메시지나 보낸 뒤 `python binance_alert.py --get-chat-id`
4. 나온 숫자를 `config.json` 의 `telegram_chat_id` 에 입력
5. `python binance_alert.py --test` 로 테스트 메시지 확인
6. `run.bat` 더블클릭 (또는 `python binance_alert.py`) 으로 감시 시작

첫 실행 때는 지금 올라와 있는 공지를 기준점으로 저장하고, 그 뒤에 올라오는 새 공지만 보냅니다.
최근 공지로 미리 보고 싶으면 `python binance_alert.py --send-recent 3`.

## 거래 재개 리마인더

주식분할·계약 단위 조정 공지가 오면 본문의 일정표에서 현물/선물 **거래 재개 시각**을 뽑아
`reminders.json` 에 저장하고, 재개 30분 전쯤 `⏰ N분 후 거래 재개` 메시지를 한 번 더 보냅니다.
연기·조기완료 공지가 나오면 같은 종목의 재개 시각을 새 시각으로 덮어씁니다.

분할 공지와 리마인더에는 **분할 환산 가격**도 들어갑니다 (예: 1-for-8 역분할 → `2.02 → 16.16 (×8)`).
리마인더에는 먼저 재개된 선물 가격과 환산가의 차이도 참고로 보여줍니다.
이미 지나간 공지의 재개 일정을 등록하려면: `python binance_alert.py --remind-from <공지코드>`

## 재개 후 변동성 리포트

선물 거래가 재개되면 15분 후, 60분 후에 `📊 재개 N분 후 변동성` 메시지를 보냅니다
(정지 직전 가격·환산가, 재개 첫 거래, 고가/저가와 시각, 평소 1시간 고저폭 대비 몇 배인지).
GitHub Actions 지연 때문에 실제로는 몇 분 늦게 오며, 늦게 확인하면 가장 최근 시점 리포트 하나만 보냅니다.

리마인더·환산가·재개 후 리포트는 기본으로 **선물만** 보냅니다 (`alert_markets`).

## config.json 옵션

- `poll_interval_sec`: 확인 간격(초)
- `enabled_categories`: 받을 분류. 예) 배당을 끄려면 `"dividend"` 삭제
- `extra_keywords`: 이 단어가 제목에 있으면 무조건 알림 (예: `["SNXX", "NVDA"]`)
- `exclude_keywords`: 이 단어가 있으면 무시 (예: `["Binance Alpha"]`)
- `post_resume_report_minutes`: 재개 후 리포트 시점(분), 예: `[15, 60]` (빈 목록 = 끔)
- `alert_markets`: `["futures"]` 선물만 / `["futures", "spot"]` 현물도
- `resume_reminder_minutes`: 재개 몇 분 전에 리마인더를 보낼지 (0 = 끔)
- `always_send_catalog_ids`: 키워드와 상관없이 모두 보낼 게시판 (48 신규상장, 161 상장폐지)

## GitHub Actions로 24시간 실행 (PC 꺼져도 동작)

`.github/workflows/binance-alert.yml` 이 5분마다 `python binance_alert.py --once` 를 실행합니다.
텔레그램 토큰/채팅 ID는 저장소 **Settings → Secrets and variables → Actions** 의
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` 에 저장되어 있습니다 (코드에는 없음).

- 수동 실행/테스트: 저장소 **Actions → Binance Alert → Run workflow** (`test` 선택 시 테스트 메시지)
- 끄기: **Actions → Binance Alert → … → Disable workflow**
- GitHub에서 돌리는 동안 PC의 `run.bat` 은 켜지 마세요 (알림이 두 번 옵니다).

## PC 켤 때 자동 실행 (선택)

`Win + R` → `shell:startup` → 열린 폴더에 `run.bat` 바로가기를 넣으면 됩니다.
