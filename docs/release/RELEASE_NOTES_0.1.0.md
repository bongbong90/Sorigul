# Sorigul 0.1.0 Release Notes

## 핵심 기능
- Sorigul 0.1.0 초기 릴리스
- Local Whisper 기반 전사 지원
- Direct Colab 연동 지원
- Google Drive 자동 업로드 및 동기화
- Windows 설치형 앱 (MSI)

## 변경 사항 및 특징
- Dashboard 제거 (승인된 Intentional Change)
- privacy/local data 안전 보장 (로컬 전사 처리)
- known limitations: 
  - unsigned installer / SmartScreen 경고 발생 가능성
- third-party notices: 해당 패키지 포함

## 변경 이력

### 2026-11-30 — 실사용 기준 버전 `6b3dccf`
- 공식 Colab 전사: 실제 강의 전체(52분 34초) 전사와 Google Drive 자동 업로드를 설치본에서 처음으로 끝까지 확인했다. 중단된 실행을 검증된 청크 캐시에서 이어서 재개한다(#60, #290).
- 업로드 실패 진단: 실패한 요청 번호, 경과 시간, HTTP 상태, 실패 종류를 기록하고 실패 종류별 안내 문구를 표시한다(#296, PR #297).
- 마지막 업로드 응답 유실 복구: 원격 SHA-256이 로컬과 일치하면 재전송 없이 계속한다. 복구된 업로드의 불확실 상태만 해소한다(#296, PR #297). 실환경 검증은 후속 #298.
- 품질 경고: 오디오 끝을 넘어 디코딩된 짧은 문구는 `text_beyond_audio` 경고로 표시하고 원문은 보존한다.
- 알려진 운영 제약: 무료 Colab T4 GPU 할당이 지연·실패할 수 있다. 실패 시 런타임은 자동 정리되고 캐시는 보존되며, 사용자가 다시 시작한다(#299).
