# TRANSCRIPTION_INTEGRITY_INCIDENT_AND_FIX

P0 — Transcription Integrity / False Completion (2026-12-12)

## Local 입력 복구 계약 (P0-C, 소스 검수 단계)

Core는 Local 파일마다 크기·mtime_ns·파일 ID를 2초 간격으로 확인한다(안정화 최대 30초). 입력 시도마다 앱 전용 local-input 아래 새 UUID 디렉터리에 input.mp3를 독점 생성한다. 복사 스트림, staging 재읽기, 원본 재읽기의 SHA-256과 원본 상태가 일치해야 Worker를 시작한다. 최초로 확정한 identity를 재시도에도 유지한다. 최종 bundle 교체 직전 원본을 다시 해시한다. 기존 Validator, 저장 트랜잭션, Stop/Cancel, Skip 및 Drive 사전 검증은 계속 적용된다.

Local protocol 2는 명시적인 staging 및 FFmpeg 절대 경로를 요구한다. 설치 Core는 번들 sibling을, 개발 환경은 기존 resolver를 사용한다. Worker는 Mutagen MP3 예상 길이와 mono 16 kHz s16le PCM 샘플 수를 비교한다. 차이의 절댓값이 max(1초, 예상 길이 × 0.005)를 초과하거나 명확한 read/demux 오류, 빈 PCM 또는 홀수 바이트이면 추론을 시작할 수 없다. FFmpeg header Duration은 보조 진단이다. 공급처 파일 자체가 짧고 두 측정값이 함께 짧으면 외부 기준 없이 누락을 판별할 수 없다.

Core는 확인된 입력 부족·일시 읽기 오류·공유 충돌·복사 불일치·입력 디코딩 timeout에 한해 최대 3회 시도한다. 추가 시도 전 5초, 15초 대기하며 매번 원본을 다시 확인한다. 디스크 부족·영구 권한·파일 부재·MP3 형식 손상·유효하지 않은 독립 길이·분류할 수 없는 길이 측정 실패·확정 원본 교체는 종료한다.

입력 접근 오류 분류는 Core 복사, Mutagen 길이 측정, FFmpeg 입력 열기·demux에 같은 규칙을 쓴다. 판단 근거는 OS 오류 코드이며 메시지 문구로 코드를 추정하지 않는다. Mutagen이 감싼 OSError는 명시적 원인(`__cause__`, 첫 인자)만 인정한다. winerror 32(sharing)·33(lock) 또는 errno EAGAIN·EBUSY·EIO는 일시 오류다. ENOENT·winerror 2/3은 파일 부재, winerror 5는 영구 권한 오류다. Windows의 Python open/read와 FFmpeg 7.1은 공유 충돌·byte-range 잠금·ACL 거부를 모두 EACCES("Permission denied")로만 보고한다. 이 모호한 거부는 해당 파일을 읽기 전용으로 열어 1바이트를 읽는 확인(CreateFileW, C 런타임과 같은 공유 모드)으로 다시 판정한다. 32·33이 보이거나 거부가 더 이상 재현되지 않으면 재시도하고, 5·부재·기타 결과이거나 확인할 경로가 없으면 종료한다. 이 확인은 그 시점의 상태일 뿐 이전 실패 원인의 증거가 아니다. FFmpeg가 exit 0으로 짧은 PCM을 내면(AUDIO_DECODE_INCOMPLETE) 접근 분류가 없는 경우 기존대로 재시도한다. Worker가 같은 실패에 접근 분류를 붙였다면 Core는 그 분류가 일시 오류일 때만 재시도한다. FFmpeg는 시도당 120초, 입력 준비와 복구는 총 600초다. 복사 및 해시는 1 MiB 단위로 취소와 남은 시간을 확인한다. 동기 OS 호출 자체가 막힌 동안에는 이 확인이 지연될 수 있다. Worker가 정상 PCM을 얻으면 임시 pcm.ready를 남기고 기존 Whisper 추론을 수행한다. 이후에는 기존 Worker 시간 제한과 CUDA/CPU/fp16 정책을 적용한다.

기존 Job 이벤트에는 파일별 시도·실패·재시도·복구 결과와 입력 해시, Runtime 및 FFmpeg identity, 독립 길이·헤더·PCM 진단을 기록한다. 입력 실패에는 실패 단계(CORE_PREPARE, DURATION_PROBE, FFMPEG_OPEN, FFMPEG_READ, FFMPEG_DECODE, WORKER), 확인된 errno·winerror, 접근 분류와 확인 결과, retryable, 다음 시도, 입력 상태(RETRYING, EXHAUSTED, NOT_RETRYABLE, 성공 시 SUCCESS/RECOVERED)를 남긴다. Core는 Worker가 보낸 값 중 허용된 분류어와 정수만 기록한다. 오류 문구는 제한된 분류만 보존한다. 최종 오류는 기존 순환 core.log 계약을 따른다. Core가 staging 파일을 소유하며 Windows 커널 잠금으로 활성 시도를 표시한다. 즉시 정리가 실패하면 후속 입력 시도에서 소유권·경로·잠금을 확인한 잔여물만 제한적으로 재정리한다. 이전 protocol 1 Worker는 발견 단계에서 거부한다.

이 절의 내용은 소스 및 테스트 계약이다. 아래 사건 기록은 당시 버전을 설명한다. 설치 쌍의 재빌드·실사용 검증과 학습 사용 승인은 P0-D 이후 별도 검토 대상이다.

## 1. 장애 증상

실사용 Local Whisper 전사에서 MP3의 앞부분만 전사된 TXT/JSON/SRT가 생성되었고, 해당 파일이 `DONE`으로 판정되었다. 이후 폴더 스캔에서도 정상 결과로 인식되어 자동 Skip 대상이 되었다.

| 사례 | 원본 길이 | 마지막 segment end | 도달 비율 | 미전사 구간 음성 비율(본 분석) |
|---|---|---|---|---|
| Case A — 부동산공법 1주차 1강 | 3327.242 s | 426.94 s | 12.8 % | 0.96 |
| Case B — 부동산공법 1주차 3강 | 3523.109 s | 2075.42 s | 58.9 % | 0.91 (재구성 결과) |

Case A는 실제 불완전 결과로 검증했다. Case B의 불완전 결과는 디스크에 남아 있지 않아, 같은 MP3의 정상 재전사 결과를 2075.42 s에서 잘라 **재구성한 결과**로 검증했다. 재구성 결과는 실제 장애 원본과 동일한 증거가 아니다. GitHub Issue: #305.

두 결과 모두 형식 검증(TXT non-empty, JSON parse, SRT 존재, segments/text 일치)은 통과했다.

## 2. 실제 실행 경로와 provenance

- 설치본: Core `866ea69` (sidecar `44cdf987…`, MSI `25b6dae2`), Local Runtime `866ea69` (`f9c6c38c…`). 소스 `origin/main` = `866ea69`.
- 장애 Job: `dd1a1e62` (2026-12-12 12:38, `local_whisper`, CUDA, force 없음, Drive OFF).
- 같은 MP3의 강제 재전사 Job `3e5ea1be`(1강), `ca0b17a4`(3강)는 전 구간 전사됨.

엔진 실행 시간(Job event 기준, `Local runtime 시작` → `파일 전사 완료`):

| 파일 | 장애 실행 | 정상 재실행 |
|---|---|---|
| 1강 (55:27) | 148 s | 643 s |
| 3강 (58:43) | 425 s | 673 s |

입력 MP3는 Job 생성 약 50초 전에 쓰기가 끝났고(생성 12:37:47 → 마지막 쓰기 12:37:50), 이후 변경되지 않았다. 장애 실행과 정상 재실행은 **같은 바이트**를 입력으로 받았다.

## 3. Root cause — Partial Transcription (Defect A): SUSPECTED (강한 증거), 촉발 원인 UNKNOWN

Sorigul Local 경로에는 chunking/병합/부분 결과 채택이 없다. Worker는 `model.transcribe(path)`를 1회 호출하고 그 결과를 그대로 저장한다. 따라서 짧은 결과는 OpenAI Whisper가 반환한 것이다.

Whisper `transcribe()`는 mel 길이(`content_frames`)까지 30초 창을 진행하며, 창을 건너뛰는 경우(`no_speech_prob > 0.6` 이고 `avg_logprob < -1`)를 제외하면 모든 창이 segment를 만든다. Case A JSON의 segment id는 0–75로 연속이고, 마지막 창(seek 418.98 s)은 426.94 s에서 문장 중간("…매달이자는")에 끝난다. 정상 재실행의 같은 창은 같은 문장을 이어서 448 s까지 전사한다. 음성 비율 85–98 %인 나머지 약 97개 창이 모두 무음 skip되었을 가능성보다, **Whisper에 전달된 PCM 자체가 약 427 s에서 끝났다**는 해석이 증거에 부합한다. 실행 시간도 이를 지지한다(skip 가설이라면 창마다 decode 비용이 추가되어야 한다).

Whisper `load_audio()`는 `ffmpeg … -` 출력을 `check=True`(종료 코드)만으로 검증한다. ffmpeg는 입력 도중의 demux/read 오류를 EOF처럼 처리하고 종료 코드 0으로 끝날 수 있으므로, 짧은 PCM이 오류 없이 전체 강의로 취급되었다.

같은 바이트가 재실행에서 정상 디코딩되었으므로 일시적(transient) 현상이다. 무엇이 ffmpeg의 조기 EOF를 촉발했는지는 당시 stderr가 기록되지 않아 **확정하지 못했다**. 이번 수정은 다음 발생 시 ffmpeg stderr tail, 디코딩 길이, 선언 길이를 오류에 남긴다.

동일 기간 결과 51개의 보정 분석에서 같은 형태(꼬리 절단, 이후 구간 음성 비율 0.87–0.95)가 5건 더 확인되었다: 민법 2주차 4강, 중개사법 2주차 2강·3강, 공시법 2주차 3강·4강. 모두 2026-12-08 이후 Local 실행이다.

## 4. Root cause — False DONE (Defect B): CONFIRMED

- `TranscriptionRunner`는 `engine.transcribe()` 반환 → `OutputBundleWriter.commit()` → `DONE`. 유일한 게이트 `OutputBundleValidator`는 구조 검증만 한다.
- `FileScanner.check_bundle`도 같은 구조 검증만으로 `BundleStatus.DONE`을 반환한다. 이 값이 Job 생성 대상 선정, Runner 자동 Skip, Retry reconcile, Results/Folders에 쓰인다.
- Drive 업로드 preflight도 구조 검증만 했다.
- 어디에서도 결과를 원본 오디오 길이와 비교하지 않았다.

## 5. Local / Colab 조사

- **Local**: chunking 없음. Worker 프로토콜(stdout 단일 JSON, 출력 경로 검증, 종료 코드 처리)에는 부분 응답을 채택하는 경로가 없다. 결함은 Whisper 내부 디코딩 검증 부재(§3)에 있다.
- **Colab**: chunk plan 검증(연속 index, 300초, remainder), chunk별 worker 측 디코딩 길이 일치(`decoded_duration_mismatch`), 전 chunk 완료 후 병합이 이미 존재한다. chunk 내부에서 음성이 누락된 경우(예: HTTP 200이지만 앞 10초만 전사)는 검출하지 못했다. 또한 병합 결과가 거부되어도 chunk cache가 남아 Retry가 같은 결과를 재생산할 수 있었다.

## 6. 변경 내용

| 파일 | 변경 |
|---|---|
| `backend/src/services/transcription_integrity.py` (신규) | 공통 Integrity Validator, ffmpeg 기반 음성 활동 분석, 검증 cache, bundle checker |
| `backend/src/services/transcription_runner.py` | VERIFYING 단계에서 완전성 검증, 실패 시 FAILED(기존 bundle 보존), 성공 판정 기록, 거부 시 엔진 `output_rejected` |
| `backend/src/services/scanner.py` | 구조 검증 통과 후 완전성 검증; 불완전 → `INCOMPLETE`, 시간축 오류·검증 불가 → `INVALID_RESULT` |
| `backend/src/services/drive.py` | 업로드 preflight에서 완전성 검증, 실패 시 `DRIVE_PREFLIGHT_INTEGRITY` |
| `backend/src/engines/official_colab.py` | `output_rejected`: 거부된 결과를 만든 chunk cache 해제 |
| `backend/src/local_runtime_main.py` | Whisper와 동일한 ffmpeg 명령으로 직접 디코딩 후 길이 검증, 검증된 waveform을 `model.transcribe`에 전달, `AUDIO_DECODE_INCOMPLETE` |
| `backend/src/engines/local_whisper.py` | `AUDIO_DECODE_INCOMPLETE` 매핑, worker의 디코딩 길이를 결과 metadata로 전달 |

Whisper 모델, inference 옵션, Local physical chunking, faster-whisper, Resume, UI 화면 구성, Drive bundle 종류, JSON `text`/`segments` 계약은 바꾸지 않았다. 새 의존성은 없다.

## 7. 완전성 검증 알고리즘

1. **원본 길이**: mutagen header 길이. 실패하면 ffmpeg 전체 디코딩 길이. 둘 다 실패하면 `INTEGRITY_VERIFICATION_UNAVAILABLE` (DONE 아님).
2. **시간축**: 유한/비음수/start ≤ end, 원본 길이 + 30 s 초과 금지, 5 s 초과 overlap 금지, 동일 segment 중복 금지 → `SEGMENT_TIMELINE_INVALID`.
3. **엔진 디코딩 길이**(Local): 원본보다 max(5 s, 2 %) 이상 짧으면 `AUDIO_DURATION_MISMATCH`.
4. **미전사 구간**: 텍스트가 있는 segment 기준 leading / internal / trailing gap. trailing 구간은 항상 파일의 실제 끝까지 디코딩한다(header가 짧게 선언된 경우도 차단).
5. **음성 활동**: 150–4000 Hz 대역, 50 ms 프레임 RMS(ffmpeg `astats`). 활동 임계값 = max(-50 dBFS, 해당 파일 전사 구간 10 % 분위 + 10 dB, 전사 구간 중앙값 - 25 dB). 1초 블록 중 활동 프레임 30 % 이상 **그리고** 블록 내 변조폭(p90 - p20) 6 dB 이상인 블록만 음성 유사로 센다(지속 hum·tone 제외).
6. **판정**: 20 s 이상 gap에서 (음성 유사 블록 ≥ 15 s **그리고** 음성 유사 블록 / 분석 길이 ≥ 0.5) **또는** 음성 유사 블록 ≥ 120 s → `TRANSCRIPTION_INCOMPLETE`. 120 s 기준은 gap 길이가 아니라 **음성 유사 시간**이므로, 120 s 이상의 실제 무음은 실패 사유가 되지 않는다.
7. **검증 실행 실패**: ffmpeg 실행·디코딩·분석이 실패하면 공백 유무와 관계없이 `INTEGRITY_VERIFICATION_UNAVAILABLE`(DONE 아님, cache 미저장)이다.

RMS·VAD는 보조 지표이며 모든 단어가 전사되었음을 증명하지 않는다.

## 8. Threshold 근거 (보정 데이터, 2026-12-12)

실제 강의 결과 51개(정상 44, 불완전 7)에 대해 read-only로 측정했다.

- 정상 결과의 trailing gap: 0–14 s. 20 s 이상 internal gap은 2건뿐이고 음성 비율은 0.0, 0.2(실제 휴지).
- 불완전 결과의 미전사 구간 음성 비율: 0.87–0.96.
- 20 s 후보 기준, 50 % 비율 기준은 두 집단 사이에 넓은 여유가 있다. 15 s 최소값은 짧은 파일의 잡음 오탐을 막고, 120 s 절대값은 긴 휴식 중 일부 강의가 누락된 경우를 잡는다.
- 정책 변경 시 `POLICY_VERSION`을 올려 이전 판정 cache를 무효화한다.

## 9. 기존 결과 검사 방식과 정상 결과 보존

- 일괄 점검 기능(작업지시서 §20)은 추가 지시에 따라 범위에서 제외했다.
- 기존 결과는 일반 폴더 스캔 시점에 검증된다. 불완전한 결과는 `INCOMPLETE`로 보여 자동 Skip되지 않고 새 작업 대상이 된다. 파일은 삭제하거나 수정하지 않는다.
- 새 결과는 staging → 완전성 검증 → staging 구조 검증 → 교체 → 최종 검증 순서다. 완전성 실패 시 교체 전에 중단되므로 기존 TXT/JSON/SRT는 그대로 남는다(테스트로 바이트 동일성 확인).

## 10. 검증 성능

- 정상 결과: trailing 구간 ffmpeg 1회, 약 0.13 s.
- 20 s 이상 gap이 있는 결과: 기준 구간 6회 + gap 분석, 0.8–4.2 s(48분 gap 기준 최대).
- 판정은 `%LOCALAPPDATA%\Sorigul\cache\integrity\`에 MP3·TXT·JSON·SRT 크기/mtime과 정책 버전으로 저장한다. Runner는 commit 직후, 디스크의 JSON이 방금 쓴 결과와 같을 때만 판정을 기록한다. 스캔은 검증 전후 fingerprint가 같을 때만 기록한다. 검증 불가 판정은 저장하지 않는다.
- 추가 PCM/chunk 영구 저장 없음. 메모리 사용은 Whisper 자체 디코딩과 동일하다.

## 11. 테스트

`backend/tests/test_transcription_integrity.py` (70개): Case A/B 실제 수치, 정상 장편, 종료·시작 무음, 중간 휴식, 지속 hum, 중간·시작 누락, 시간축 오류 3종, 원본 길이 불명, 음성 분석 불가, header 길이 축소, 실제 ffmpeg 합성 오디오(유니코드 경로 포함), 스캔/자동 Skip, cache 재사용·무효화·정책 버전, 기존 정상 bundle 보존, A 실패/B 성공, 알림 미발생, Stop 중 검증, Colab 형태 병합(remainder 누락, chunk 누락·중복, 불완전 200 응답) 및 cache 해제, Drive 업로드 차단, worker 디코딩 검증.

기존 테스트는 assertion을 바꾸지 않았다. 가짜 바이트 MP3를 쓰는 기존 테스트용으로 `backend/tests/conftest.py`에 VALID 대체 checker를 두었고, 완전성 테스트는 `@pytest.mark.real_integrity`로 실제 checker를 쓴다. Worker 프로토콜 테스트는 기존 synthetic inference 옆에 synthetic decode를 추가했다.

## 12. 설치본 반영

이 문서 작성 시점에서는 **소스 수정만 완료**되었다. Core sidecar와 Local Runtime 모두 변경되었으므로(`local_runtime_main.py`는 Runtime release input) 기존 build/packaging 계약대로 둘 다 재빌드하고 설치해야 한다. 설치본 검증 결과는 별도로 기록한다.

## 13. 남은 위험

- Defect A의 촉발 원인 미확정. 이번 수정은 짧은 디코딩을 즉시 실패로 바꾸고 진단을 남길 뿐, 재발 자체를 막지는 않는다. 자동 재디코딩(1회) 같은 재시도는 승인된 재시도 정책을 넘으므로 추가하지 않았다.
- 휴식 중 배경 대화·음악이 음성 유사로 판정되면 정상 파일이 반복 실패할 수 있다(보정 데이터에서는 미발생).
- Whisper가 실제 음성 창을 무음으로 건너뛰는 경우도 누락으로 판정되며, 재전사로 해결되지 않을 수 있다.
- 20 s 미만의 누락, segment 내부 환각/반복은 검출 대상이 아니다.
- Colab 결과는 공통 게이트로 보호되지만 실제 Colab 실행 검증은 하지 않았다.
