# Daily Stock Analysis ｜ 한국 주식 AI 분석

[简体中文](../README.md) · [English](README_EN.md) · [繁體中文](README_CHT.md) · [日本語](README_JA.md) · **한국어**

관심 종목을 매일 자동으로 분석합니다. 종목별 리포트에서 주가 흐름, 관련 뉴스, 주의해야 할 위험 요인을 한눈에 확인할 수 있습니다.

**삼성전자(`005930.KS`)로 첫 한국어 리포트를 만들어 보세요.** 코스피 종목은 코드 뒤에 `.KS`, 코스닥 종목은 `.KQ`를 붙입니다. 미국 주식(`AAPL` 등)도 같은 목록에 추가할 수 있습니다.

[![종목별 분석 결과와 기록을 보여 주는 화면](assets/readme_workspace_preview.gif)](assets/readme_workspace_tour_20260510.gif)

> `REPORT_LANGUAGE=ko`로 설정하면 한국어 리포트를 받을 수 있습니다. 웹 화면의 메뉴와 설정은 영어와 중국어로 제공됩니다.

## 첫 리포트 만들기

GitHub Actions를 사용하면 PC에 프로그램을 설치할 필요가 없습니다. AI 모델 사용료가 발생할 수 있습니다.

### 1. 내 저장소 준비하기

[원본 저장소](https://github.com/ZhuLinsen/daily_stock_analysis)를 `Fork`한 다음, 내 저장소에서 `Settings → Secrets and variables → Actions`를 엽니다.

### 2. 설정값 3개 등록하기

`New repository secret`을 눌러 아래 항목을 하나씩 등록합니다.

| Name | Secret |
| --- | --- |
| `STOCK_LIST` | `005930.KS` |
| `REPORT_LANGUAGE` | `ko` |
| `GEMINI_API_KEY` | 본인의 Gemini API 키 |

다른 모델을 사용하려면 세 번째 항목을 [해당 서비스의 키](LLM_CONFIG_GUIDE_EN.md)로 바꾸세요.

### 3. 실행하고 결과 확인하기

1. `Actions`를 활성화한 뒤 `每日股票分析 → Run workflow`를 엽니다.
2. `mode`에서 `stocks-only`를 선택합니다. 휴장일에 테스트하려면 `force_run`을 체크한 뒤 `Run workflow`를 누릅니다.
3. 실행이 끝나면 실행 결과 페이지의 `Artifacts`에서 `analysis-reports-<run_number>`를 내려받고 압축을 풀어 `reports/` 폴더를 엽니다.

평일에는 자동으로 실행됩니다. 한 번만 시험하려면 실행이 끝난 뒤 `每日股票分析 → … → Disable workflow`를 선택하세요.

## 다음 단계

- `STOCK_LIST`를 `005930.KS,000660.KS,AAPL`로 바꾸면 여러 종목을 함께 분석할 수 있습니다.
- [이메일이나 Telegram으로 받기](notifications_EN.md) · [데스크톱 앱 사용하기](beginner-client-setup_EN.md) · [시장별 지원 범위](market-support_EN.md) · [영문 문서](INDEX_EN.md)

[MIT 라이선스](../LICENSE) · 이 프로젝트는 정보 제공을 목적으로 하며 투자 자문을 제공하지 않습니다.
