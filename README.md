# 📱 Naver Feed Assistant (네이버 피드 어시스턴트)

> **Human-in-the-loop 모바일 피드 순회 · 안전한 공감 · 댓글 초안 자동입력 · Enter 승인 시스템**

---

## 🌟 핵심 특징

1. **Human-in-the-loop 반자동 승인 워크플로**:
   - 프로그램이 피드를 순회하며 공감을 확인하고 댓글 초안을 입력해 줍니다.
   - 사용자가 내용을 수정한 뒤 **`Enter`를 누르면 최종 등록**되며 다음 글로 자동 이동합니다.
2. **실수 클릭/취소 방지 3단계 상태 판별 (`LikeState`)**:
   - `LIKED` (기 공감): 아무것도 하지 않음 (기존 공감 유지)
   - `NOT_LIKED` (미공감): 안전하게 공감 클릭 후 `LIKED` 전이 검증
   - `UNKNOWN` (불명확): **취소 방지를 위해 절대 클릭 금지**
3. **댓글 등록 성공 엄격 검증 (`CommentSubmitState`)**:
   - 단순 버튼 클릭이 아닌, 에디터 비워짐 및 DOM 렌더링을 실제 검증하여 `SUBMITTED`로 기록합니다.
4. **Clean Architecture 모듈 분리**:
   - `app/` (Models, State Machine, PostProcessor, FeedController)
   - `browser/` (단일 Persistent BrowserSession, Multi-Page, ProfileLockManager)
   - `naver/` (MobileDOMResolver, InteractionService, FeedSources)
   - `services/` (Config v2, DraftService, Structured History v2)
   - `ui/` (CustomTkinter Feed Assistant GUI)

---

## ⌨️ 단축키 안내

댓글 초안이 입력된 상태에서 에디터 포커스 중:
- **`Enter`**: 댓글 최종 등록 및 다음 게시글로 이동
- **`Shift + Enter`**: 줄바꿈 (여러 줄 댓글 작성)
- **`Escape (Esc)`**: 이번 게시글 건너뛰기

---

[M1 설치와 로컬 모델 미리보기, 개인 문체 자료 복구](docs/M1.md)

## 🚀 실행 방법

```bash
# 의존성 설치
pip install -r requirements.txt
playwright install chromium

# 프로그램 실행
python3 main.py
```

### 추천 피드와 Gemini 연결

추천 카드에서 한 글에 귀속되는 명확한 공감 수(기준 이상)나 이웃 수(상한 초과)가 확인되면 상세 이동을 생략합니다.
카드에서 판정할 수 없으면 기존 상세 검사를 유지합니다. 로그의 `stage=card`와 `stage=cache`는 각각 카드 수치와 이전 프로필 조회 결과로 제외한 경우입니다.
캐시는 실행 중에만 유지합니다. 이웃 수 10분, 오늘 방문자 수 2분(한국 자정까지), 비공개 30초이며 조회 실패는 저장하지 않습니다.

피드 작업 탭에서 확장 응답 상태를 확인할 수 있습니다. 1초 간격으로 로컬 브리지의 마지막 응답을 읽습니다.
연결됨은 브리지 준비 상태를 뜻하며 실제 생성·등록 결과는 별도입니다.

v3.5 댓글은 중복과 자동 등록 등을 제외한 최근 검토 댓글 최대 50건에서 문체를 계산합니다.
5건부터 물결표 선호를 반영하고 이 중 직접 수정한 댓글이 3건 이상이면 길이를 줄이거나 강조어를 덜어낸 경향도 참고합니다.
최근 등록 댓글 5건과 같은 문장은 개인화 예시에서 뺍니다.

### 제외 글 대기 시간

세부 옵션의 간격 조절에서 **제외 글→다음**을 설정합니다. 기본값은 0.3~0.8초입니다.
두 값 모두 0이면 판정 직후 이동합니다. 페이지 로딩과 판정 자체에 걸리는 시간은 별도입니다.
상세 글의 주제나 수치 조건으로 건너뛰면 일반 다음 글 대기와 랜덤 휴식은 생략합니다.
이미 공감 동작을 수행한 경우에는 일반 간격을 유지합니다. 수동 스킵은 즉시 이동합니다.

### 권장 사용 순서:
1. `🌐 로그인 창 열기` 버튼을 눌러 네이버 로그인 1회 완료 후 브라우저 닫기 (`data/user_profile`에 영구 저장).
2. 피드 대상(이웃 새글 / 추천 탐색 / 직접 URL) 선택 및 기본 문구 설정.
3. `▶ 피드 작업 시작` 클릭!
4. 브라우저에서 댓글 내용을 확인/수정하고 `Enter`를 누르며 쾌적하게 피드를 순회합니다.

---

## 🧪 테스트 실행

```bash
python3 -m unittest tests/test_units.py
```

## macOS 더블클릭 실행

최초 1회만 의존성과 Playwright 브라우저를 설치한 뒤 프로젝트 폴더의 **`Naver Blog Assistant.command`**를 더블클릭하면 실행됩니다. 실행 때마다 설치하지 않으며, 프로젝트 안에 `.venv/bin/python`이 있으면 그 환경을 우선 사용합니다.

```bash
cd /Volumes/무제/jusik/naver-blog-bot-v12-recovery
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
```

네이버 로그인 쿠키는 `data/user_profile`에 보존됩니다. 프로필이 사용 중이면 기존 브라우저를 강제 종료하지 않고 안내 후 작업을 중단합니다.
