# Sorigul Current Release Status

This is the living current release ledger, not a historical validation artifact.

## 2026-11-30 실사용 기준 버전 — 운영 단계 전환

사용자 승인에 따라 아래 설치본을 실제 공인중개사 강의 전사의 **실사용 기준 버전**으로 유지하고 운영 단계로 전환한다. 이 절은 개인 실사용 기준을 기록하며, 아래 `RELEASE READY` 등 공식 릴리스 게이트의 판정을 바꾸지 않는다.

**기준 버전**

| 항목 | 값 |
|---|---|
| Source HEAD | `6b3dccff711a921ffb4ab4fb7f4c560d55698316` (main = `integration/study-use-final-candidate`) |
| 설치 제품 | Sorigul 0.1.0, ProductCode `{BA2F3E14-1A1E-4BBD-B393-25FEC26F2333}`, 2026-11-30 User 계정 설치 |
| MSI | SHA-256 `d1141927…`, 72,867,840 B |
| Core sidecar | `sorigul-backend.exe` SHA-256 `8e6343cf…` |
| Local Runtime v1 | SHA-256 `5afee7fa…`, manifest `source_head` = Source HEAD |
| 복구 지점 | `%LOCALAPPDATA%\Sorigul\recovery-20261130-194807` (설치 전 사용자 데이터·캐시, 롤백 MSI `cf34c53`, RESTORE.txt) |

**실제 실행 근거 (2026-11-30, job `eb50c371`)**

- 대상: 실제 강의 `기본이론_민법_1주차_1강.mp3` (52분 34초, 300초 청크 11개), 공식 Colab 무료 T4.
- 재개: 이전 실행의 검증된 청크 0~7을 캐시에서 재사용하고 index 8~10만 GPU 전사했다. 런타임 할당부터 완료까지 약 3분 10초.
- 결과: 11개 청크 병합 748 세그먼트, 청크 경계 이상 0, 길이 0 행 0. TXT·JSON·SRT 서로 일치.
- Drive: 선택된 목적지 아래 자동 업로드, 세 파일의 크기와 SHA-256이 로컬과 일치.
- 종료 상태: checkpoint `COMPLETED`, 결과 저장 후 캐시 해제, 런타임 소유권 기록 CLEANED, Google 활성 런타임 0개.
- 이로써 #60, #290, #296의 완료 조건(실제 강의 전체 전사와 Drive 자동 업로드 성공)을 충족했다.

**남은 운영상 제약과 후속 항목**

- **무료 GPU 할당 (#299):** 무료 T4 할당이 지연되거나 실패할 수 있다(2026-11-27, 2026-11-30 19:53 실패 / 같은 날 20:12 성공). 실패 시 전사는 시작되지 않고 런타임은 자동 정리되며 캐시는 보존된다. 사용자가 시간대를 바꿔 다시 시작한다. 자동 재시도·추가 런타임·유료 자원·Local 자동 전환은 하지 않는다.
- **SHA-256 업로드 복구 (#298):** 오프라인 검증 완료(PR #297). 실환경에서는 업로드 오류가 아직 발생하지 않아 **미검증**이다. 실사용 중 자연 발생한 사례로만 확인한다.
- **환각 의심 문구:** 오디오 끝을 넘어 디코딩된 짧은 문구(예: 청크 5 끝 "시청해주셔서 감사합니다.")는 `ColabQualityCheck`(`text_beyond_audio`) 경고만 남기고 원문을 보존한다. 이 정책을 유지한다.
- 이 기준 버전에서는 추가 제품 코드 수정, 빌드, 재설치, 인증 변경, 검증 목적의 Colab 런타임 생성을 하지 않는다.

## Source lineage

- Package A: COMPLETE — prior remote verification recorded
- Package B: COMPLETE — prior remote verification recorded
- Package C: COMPLETE — prior remote verification recorded
- Package D: COMPLETE — prior remote verification recorded
- Package E: COMPLETE — canonical source regression LOCAL PASS

`RELEASE READY = NO`

`PRE-BUILD SOURCE READY = REQUIRES PREFLIGHT`

## #189 approved protected-directory classification (2026-10-14 KST)

B implementation is approved on `fix/189-protected-dir-mtime-classification`, based on
Integration HEAD `28ba869bec598e8d436d0877d13a28194c305aff`. The only permitted difference
is `write_ticks` on non-reparse directory entries at
`%LOCALAPPDATA%\com.sorigul.desktop\EBWebView` or below it. All protected entry paths,
counts, file/directory types, reparse flags, attributes, file sizes/timestamps and existing
settings/jobs SHA256 must match, with no other captured differences. File changes,
additions/deletions, other protected-folder changes and existing auth/settings failures
continue to block activation or HARD STOP an active session.

Activation and each canonical Status use the same comparator. `PROTECTED_DIFF.json`
retains exact root/entry/field before/after differences and stage history. A permitted
`DIR_MTIME_ONLY` result is not `ZERO_CHANGE_PASS`: final Acceptance must state that an
allowed metadata difference was observed, even if a later comparison is `NO_CHANGE`.
Uncaptured file content/properties remain NOT VERIFIED; collection scope is unchanged.

#113 remains OPEN / HARD STOP. Run `Sorigul_20261013_28ba869_5d228713b92d` and its
historical CASE C evidence are preserved, never retrospectively PASS. Standalone 43ms
cause forensics remain deferred. Target: 2026-10-25 stabilization / 2026-10-26 study use.

This work stops after synthetic regression, commit/push, Integration-targeted PR and
GitHub readback. PR review and Integration incorporation remain pending; no auto-merge.
The existing installation, user data and Runtime are retained. No Local/Core/MSI build,
uninstall/install, installed acceptance or Fresh #113 is performed in this work unit.

After Integration review/incorporation, establish the new exact Source HEAD, canonical
preflight and new Release Freeze. Before the conditionally approved clean-install
ProductCode removal: prepare Fresh #113, verify Desktop/Backend/Owned Child 0 and TCP
8000 FREE, confirm the exact installed ProductCode, no related writers or in-progress
MSI transaction, and preservation of settings/auth/MP3/results and existing Runtime.
Log removal with administrator privileges; any unmet condition or unexpected state is STOP.

The current source cannot be called release-ready until one fresh Local Runtime / Core / MSI set
from the frozen Release Candidate HEAD passes clean install, installed Core/Local provenance
pairing and installed CUDA synthetic validation, followed by the real Local gate. Prior isolated
or stopped-attempt artifacts are historical evidence only and cannot satisfy fresh #113.

#150, #154, #159, #161 and #55 canonical preflight orchestration are complete.
#113 remains OPEN / BLOCKED. The stopped run `Sorigul_20261003_14c72f0_35d302a0f2b7`
acquired a lock and denied competing acquisition, but its ad-hoc PS5 guard could not use
Get-FileHash and exited before protected baseline capture. Artifact invocation count was 0.
This is a release harness/bootstrap defect; no product/runtime/artifact defect was established.

The current sequence is #164 repository-owned session bootstrap → final-HEAD canonical
preflight rehearsal PASS including bootstrap probe → exact source Freeze → separately
authorized BOOTSTRAPPING → protected baseline + final recheck → SESSION_ACTIVE →
#113 Fresh Artifact / Install Gate. The preflight rehearsal is deliberately outside the artifact session
and must not build Local/Core/MSI artifacts or install/uninstall Sorigul.
Probe uses the same guard without an actual run_id or activation. The canonical script is
`scripts/run_113_session_bootstrap.ps1`; inline/ad-hoc guard commands are not the contract.
This work unit does not start a real artifact session, build, install, use actual MP3 or merge.

## CUDA release requirement

The required candidate has all of the following:

- Local Runtime manifest exact scalar `torch_requirement = "torch==2.13.0+cu130"`
- Local Runtime manifest exact scalar `expected_cuda = "13.0"`
- `torch.version.cuda == 13.0`
- `torch.cuda.is_available() == true`
- `torch.cuda.device_count() >= 1`
- a successful real CUDA tensor computation

Core build manifest owns Core provenance only; `torch_requirement` / `expected_cuda` must be
absent from Core and must not be consumed by the Core/MSI installer. Local runtime discovery
validates Local identity fail-closed, including installed Local/Core `source_head` equality.

The Phase5B CPU-only installer artifact is historical evidence only and is not a final Local GPU
candidate. Its actual Local gate result (`CUDA unavailable` followed by CPU fallback) is
`INVALID RELEASE EVIDENCE`.

## Zero-cost status

No billable external operation has been run during A-E source remediation. No paid CI is part of the
canonical validation. If possible paid-credit consumption cannot be safely excluded for a real Colab
gate, that gate remains `PENDING_ZERO_COST_EXTERNAL_VALIDATION`. The Local engine is the primary
release path that can be validated without external paid-credit consumption.

TryCloudflare Quick Tunnel is only a best-effort connection to a user-started Colab runtime. It is an
existing free/accountless research path with testing/development operational limitations. Sorigul
does not automatically provision a paid or managed replacement.

## Artifact checkpoint / retry policy

A failure is classified by whether artifact identity remains trustworthy, not only by which
stage number failed. A prior PASS stage may be retained when exact source HEAD, artifact
run_id, release-input identity, manifest identity, artifact SHA-256/size and required
self-test evidence are unchanged.

If a later failure is only a harness/invocation error (for example cwd, command construction,
environment forwarding or log collection) and it does not mutate those identities, retry only
the failed stage under the same run_id and record the prior attempt as superseded.

HARD STOP and checkpoint invalidation remain mandatory for source/release-input changes,
artifact content/self-test failure, hash/provenance mismatch, manifest/source ambiguity,
MSI identity ambiguity, install identity ambiguity, protected-user-data mutation,
orphan/port cleanup failure or restoration failure. Single Writer loss after SESSION_ACTIVE
is HARD STOP. Before activation a bootstrap failure is ARTIFACT SESSION NOT STARTED,
with provisional evidence retained and owned child/lock cleanup required. Only runs that
passed SESSION_ACTIVE may supply final artifact evidence. Canonical Status PASS/ACTIVE
is mandatory at each stage boundary and revalidates full release-input SHA256.

## Required official release gate

The order is fixed:

1. source-changing work complete and source regression PASS
2. canonical #113 preflight rehearsal PASS including shared guard probe; no artifact session/build/install
3. Release Freeze: exact final Release Candidate HEAD and all tracked-file SHA256 identities
4. canonical session bootstrap: provisional run_id, repository-wide Single Writer, stable heartbeats, competing DENIED, protected baseline, final recheck, atomic SESSION_ACTIVE
5. fresh Local Runtime build, isolated CUDA self-test and Local identity/manifest/hash
6. fresh Core build, isolated Core self-test, Core provenance/size/hash and payload exclusions
7. fresh MSI from the same frozen HEAD and current-run Core manifest/hash
8. clean install
9. installed Core/Local provenance pairing and fail-closed Local runtime discovery
10. installed health/process/JobObject
11. installed CUDA synthetic tensor
12. bundled sibling ffmpeg
13. Unicode/temp synthetic scan
14. no-user-data verification
15. only then actual Local MP3 gate
16. optional zero-cost-safe external Colab gate
17. optional zero-cost-safe Drive TXT/JSON/SRT gate
18. Folders/retry/cleanup verification
19. supervised shutdown only with explicit user approval
20. final ledger and #114 Study Workflow Regression

Until the synthetic installed gates pass, the real MP3 gate is blocked. Actual Windows shutdown is
also blocked without immediate explicit user approval.
