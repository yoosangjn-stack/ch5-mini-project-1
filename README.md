# Chapter 5 미니프로젝트 #1 · 음성 비즈니스 메일 자동화 에이전트

녹음 파일 하나에서 수신자, 용건, 마감 기한을 읽고 한국어 비즈니스 메일을 작성한다. 주소록을 갱신한 뒤 제목과 본문을 검수하고, 필요하면 최대 두 번 고쳐 쓴다. 과제의 발송 단계는 완성된 메일을 **서버 콘솔에 기록**한다.

## 실행 · Windows PowerShell

Python 3.12, PostgreSQL 16 또는 Docker Desktop, Google AI Studio의 Gemini API 키를 준비한다. 아래 명령은 프로젝트 폴더에서 실행한다.

```powershell
Copy-Item .env.example .env
notepad .env
```

`.env`의 `GOOGLE_API_KEY`에 발급한 키를 입력한다. 기본 모델은 `gemini-3.6-flash`다. Docker를 사용하면 기본 DB 포트는 **5433**이다. 기존 PostgreSQL을 사용하려면 빈 DB를 만들고 `DATABASE_URL`을 해당 주소로 바꾼 뒤 첫 번째 명령을 건너뛴다. DB 계정에는 테이블 생성 권한이 필요하다.

```powershell
docker compose up -d --wait postgres
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

브라우저에서 [실행 화면](http://127.0.0.1:8000/) 또는 [Swagger UI](http://127.0.0.1:8000/docs)를 연다. 실행 화면에서 기본값 `sample.wav`로 **메일 작성 → 실행 이력 조회**를 누른다. 제공 음성은 “Alex Kim에게 금요일 오후 5시까지 수정 송장을 요청해 달라”는 영어 메모다. 영어 원문 전사, 언급 주소 `alex@example.com`, 용건과 기한이 보존되었는지 확인할 수 있다. 자신의 녹음은 `audio/`에 넣고 파일명과 새 실행 ID를 입력한다.

## 워크플로우

```mermaid
flowchart TD
    A["음성 분석 · 엔티티 추출"] --> B["주소록 조회 · 갱신"]
    B --> C["메일 품질 검수"]
    C --> D{"4점 이상 또는 보완 2회?"}
    D -->|아니오| E["초안 보완"]
    E --> C
    D -->|예| F["최종 메일 콘솔 기록"]
```

| 노드 | 입력에서 최종 상태까지 |
| --- | --- |
| process_audio | WAV 등의 파일 바이트를 MIME 타입과 함께 Gemini에 직접 전달한다. Pydantic으로 전사문, 이름, 언급한 이메일, 용건, 기한, 제목, 본문을 추출한다. 기한을 언급하지 않으면 null이다. |
| sync_contacts | PostgreSQL contacts 테이블에서 이름 키로 조회·갱신한다. 주소를 언급하면 등록 또는 변경하고, 생략하면 기존 주소를 쓴다. 처음 등장한 이름에 주소가 없으면 이름 해시 기반의 재현 가능한 example.com 예시 주소를 등록한다. 동명이인은 구분하지 않는다. 갱신 후 전체 주소록을 contacts_db에 담는다. |
| critique_draft | 공손한 어조(격식), 요청의 명확성·간결성, 마감 기한 명시·정확성을 각 1~5점으로 평가한다. 세 항목의 최저점을 라우팅 점수로 사용하고 항목별 점수와 피드백을 저장한다. |
| refine_draft | 원문과 피드백을 바탕으로 제목과 본문을 다시 작성하고 iteration_count를 1 올린다. 원문에 없는 기한을 추가하지 않도록 지시한다. |
| send_email | quality_score가 4 이상이거나 보완이 두 번 끝나면 수신 주소·제목·본문을 콘솔에 기록한다. 종료 사유는 각각 quality_passed 또는 revision_limit이다. |

## REST API와 상태 이력

| 메서드 | 경로 | 결과 |
| --- | --- | --- |
| POST | `/v1/voice-mail/process` | audio_path와 thread_id를 전달하면 그래프를 비동기 실행하고 최종 상태를 반환한다. |
| GET | `/v1/voice-mail/{thread_id}/history` | 시간순 체크포인트와 최신 상태를 반환한다. 각 단계의 초안, 평가, 다음 노드를 확인할 수 있다. |

```powershell
$body = @{ audio_path = "sample.wav"; thread_id = "mail-demo-01" } | ConvertTo-Json
$result = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/voice-mail/process" -ContentType "application/json" -Body $body
$result | Select-Object recipient_name, recipient_email, deadline, subject, body, quality_score, iteration_count, completion_reason
Invoke-RestMethod "http://127.0.0.1:8000/v1/voice-mail/mail-demo-01/history" | ConvertTo-Json -Depth 12
```

FastAPI lifespan이 AsyncPostgresSaver.setup()을 호출해 체크포인트 테이블을 준비한다. graph.ainvoke()가 사용한 thread_id로 재시작 후에도 이력을 조회한다. 주소록은 PostgreSQL contacts 테이블에 누적되며, 스냅샷의 contacts_db에는 해당 실행 시점에 갱신된 전체 주소록이 담긴다. 동일 ID와 동일 파일로 완료 요청을 반복하면 기존 결과를 반환한다. 같은 ID로 다른 파일을 제출하거나 같은 ID가 실행 중이면 409, 없는 이력은 404, 잘못된 파일 경로는 422다.

## 검증

Python 3.12와 PostgreSQL 16으로 7개 테스트를 수행했다. 파일 범위 검사, 주소록 신규·변경·재사용, 첫 평가 통과, 한 번 보완 후 통과, 두 번 보완한 뒤 종료, 실패 후 재시도, 서버 인스턴스 교체 후 이력 조회를 포함한다. 테스트는 모델 응답을 고정해 분기를 재현한다. Google SDK가 생성한 요청에 샘플 WAV 원본과 MIME 타입이 들어가는 것도 로컬 HTTP 수신기로 확인했다. 실제 Gemini 전사 정확도와 해당 계정의 모델 이용 가능 여부는 API 키를 설정하고 샘플을 실행해 확인해야 한다.

아래 명령은 Compose 개발 DB와 분리된 테스트 DB를 처음 만들 때 사용한다. 이미 있으면 첫 줄을 생략한다. 비밀번호를 변경했다면 TEST_DATABASE_URL에도 반영한다.

```powershell
docker compose exec postgres createdb -U voicemail voicemail_test
$env:TEST_DATABASE_URL = "postgresql://voicemail:change_me_local@127.0.0.1:5433/voicemail_test"
.\.venv\Scripts\python.exe test_workflow.py
```

## 파일과 참고 교안

| 파일 | 역할 |
| --- | --- |
| main.py | API, Jinja2 화면 연결, 비동기 체크포인터와 요청 재실행 처리 |
| workflow.py | VoiceMailState, 다섯 노드, 조건부 엣지, 주소록 upsert |
| models.py | 네이티브 오디오 입력, 구조화된 추출·검수·보완 응답 |
| templates/index.html | 메일 작성과 실행 이력 조회 화면 |
| test_workflow.py | PostgreSQL을 사용한 API 통합 테스트 |
| audio/sample.wav | 가상 수신자와 수정 송장 요청을 담은 실습용 녹음 |

- [미니프로젝트 #1 · 과제 안내](https://app.notion.com/p/teamsparta/1-4282dc3ef51480558dedc7fe0122cab5)
- [Chapter 5 · 워크플로우 오케스트레이션](https://app.notion.com/p/eb63559b231383159207810e631ece8a)
