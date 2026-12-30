# `talos-forge-lab` 통합 프로젝트 제안서 (A + B + C Umbrella)

> **프로젝트명**: `talos-forge-lab`  
> **현재 단계**: Phase 0 (Talos Engine 얼리 액세스 초대 키 미수령 상태 — 선행 기반 구축)  
> **오케스트레이션**: T3OS Maestro-First (로컬 Qwen $0 주력 + Claude Sonnet 5.5 100점 독립 Audit)

---

## 1. 왜 `talos-forge-lab`인가?

**Talos Engine**(`talosengine.ai`, Rust 코어 + TypeScript 스크립팅 + 내장 MCP + Argus + Headless 병렬 스웜)은 기존 인간 GUI 중심 엔진(Godot, Unreal, Unity)이나 정적 에셋/오프라인 렌더 툴(Blender MCP)과 달리, **AI 에이전트가 1초 미만 빌드 루프로 3D 월드를 생성·실행·플레이테스트·수정**하도록 설계된 AI-네이티브 3D 엔진입니다.

하지만 현재 초대제 베타 상태이므로, 키를 기다리는 동안 아무것도 안 하고 멈춰 있는 대신 **세 가지 활용 축(게임·영상·공간 트윈)을 공통 씬 스펙(`scene-spec.schema.json`) 하나로 묶는 모노레포**를 먼저 구축합니다.

---

## 2. 핵심 비교 요약 (의사결정 기준)

| 도구/엔진 | 핵심 강점 | `talos-forge-lab`에서의 역할 |
|---|---|---|
| **Talos Engine** | AI-네이티브 MCP, <1초 빌드, Argus 검증, Headless 병렬 플레이테스트, Sequencer, 롤백 멀티플레이, 2D→3D 트윈 | **메인 실시간 3D 실행·검증 엔진** (Phase 1+ 핵심 런타임) |
| **Blender MCP** | 오픈소스, 고품질 3D 모델링/리깅, Cycles 영화급 오프라인 렌더 | **에셋 제작기(glTF) & 고품질 오프라인 렌더 보완 파이프라인** (선택) |
| **Web / Three.js + FFmpeg** | 초대 키 없이 **지금 즉시(Phase 0)** 실행 가능, 브라우저 3D 프리뷰 & MP4 합성 | **Phase 0 선행 프리뷰어 & 영상 합성기** (키 수령 후에도 경량 프리뷰/포스트프로세싱 유지) |
| **Godot / Unreal** | Godot: 2D·완전 오픈소스 / Unreal: AAA 초고품질 영화 시네마틱 | 본 프로젝트의 주 타깃은 아님 (비교 벤치마크 기준선으로만 활용) |

---

## 3. 3대 트랙 통합 아키텍처

모든 트랙은 공통 선언형 스펙([`shared/schemas/scene-spec.schema.json`](../shared/schemas/scene-spec.schema.json))을 단일 진실 공급원(Single Source of Truth)으로 사용합니다.

```text
[자연어 기획서 / 도면 / 스토리보드]
                │
                ▼
  shared/schemas/scene-spec.schema.json (공통 3D 씬·카메라·검증 계약)
        │                       │
        ├── Phase 0 (즉시 실행) ├── Phase 1+ (Talos 키 수령 후)
        ▼                       ▼
  Web/Three.js 프리뷰어    Talos Engine MCP 어댑터 (.talos + TS)
  + FFmpeg MP4 합성        + Argus / Headless 자동 플레이테스트
  + (선택) Blender MCP     + Linux/Windows/Web/OpenXR VR 익스포트
```

### Track A — `tracks/game-forge/` (AI 자율 3D 미니게임)
- 자연어 게임 규칙(`specs/*.md`) → `scene-spec.json` + TypeScript 로직 → Phase 0 웹 프리뷰 검증 → Phase 1+ `.talos` 컴파일 및 **Argus 자동 플레이테스트**(클리어 가능성·충돌·프레임 드롭 자동 검증).

### Track B — `tracks/cinema-lab/` (실시간 3D 영상 & 쇼츠 스튜디오)
- 대본/스토리보드 → `scene-spec.json`의 `sequencer.tracks[]`(카메라 키프레임·조명·날씨) → 프레임 캡처 + 로컬 `ffmpeg` 합성으로 MP4 쇼츠/트레일러 자동 생성.
- 고품질 캐릭터·소품이 필요하면 **Blender MCP**로 glTF 에셋을 생성해 `assets/`로 공급.

### Track C — `tracks/twin-studio/` (2D 도면/사진 → 3D 공간 워크스루)
- 방/사무실/전시 공간의 2D 치수·도면 메타데이터 → 실측 3D 벽/가구/조명 씬 생성 + 안내 포인트(POI) + 자동 카메라 투어.
- Phase 1+에서 Talos의 2D→3D 워크스루 및 OpenXR VR 출력으로 확장.

---

## 4. 단계별 실행 계획 (키 미수령 대응)

1. **Phase 0 (즉시 착수 — 현재)**:
   - 모노레포 블루프린트 & `scene-spec.schema.json` 확정
   - `scripts/forge_ctl.py` (stdlib only): 3개 트랙 스펙 검증, 씬→프리뷰 HTML 생성, FFmpeg 스토리보드/영상 합성 래퍼, `tests/` 자동화 검증
   - 각 트랙별 최소 실행 샘플 1개씩 구축 (A: 3D 아레나 씬, B: 10초 카메라 궤도 쇼츠, C: 10m×8m 스튜디오 워크스루)
2. **Phase 1 (Talos 초대 키 수령 직후)**:
   - [`docs/talos-access-checklist.md`](talos-access-checklist.md)에 따라 Linux x64 Talos 설치 및 T3OS MCP 등록
   - `scene-spec.json → .talos` 변환기 및 TypeScript 런타임 연결
3. **Phase 2 (자율 검증 자동화)**:
   - Argus 스크린샷/물리 점검 + Headless 병렬 플레이테스트를 `AGENTS.md` 검증 명령에 편입
   - Maestro Zero-Trust 100점 독립 Audit 게이트 연동
4. **Phase 3 (실전 산출물 배포)**:
   - 플레이 가능한 미니게임 빌드, 자동 생성 3D 쇼츠 MP4, 공간 워크스루 데모 릴리즈
