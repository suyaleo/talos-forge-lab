<img src="assets/icon.svg" width="64" height="64" alt="">

# talos-forge-lab

**Talos Engine 중심 AI-네이티브 3D 통합 실험실 (Umbrella Monorepo)** — 게임(**Game Forge**), 실시간 3D 영상·연출(**Cinema Lab**), 공간 디지털 트윈(**Twin Studio**) 3개 트랙을 하나의 공통 씬/에셋 계약(`shared/schemas/scene-spec.schema.json`) 아래 통합합니다.

> **현재 상태**: **Phase 0 (Talos Engine 얼리 액세스 키 대기 중)**  
> 초대 키 수령 전에도 즉시 개발·검증 가능한 **엔진 독립 씬 스펙·검증 CLI·웹/Three.js 프리뷰·FFmpeg 영상 파이프라인·Blender MCP 에셋 파이프라인**을 먼저 구축하고, 초대 키 수령 즉시 Talos MCP + Argus + Sequencer 어댑터만 연결합니다.

---

## 3대 통합 트랙 (A + B + C)

| 트랙 | 경로 | 목표 | Phase 0 선행 가능 작업 | Talos 키 수령 후 활성화 |
|---|---|---|---|---|
| **A. Game Forge** | [`tracks/game-forge/`](tracks/game-forge/README.md) | 자연어 기획 → 3D 미니게임 + 자동 플레이테스트 | 게임 스펙, 물리/규칙 계약, 웹/Three.js 프리뷰 어댑터 | `.talos` 씬 컴파일, TypeScript 런타임, Argus Headless 스웜 검증 |
| **B. Cinema Lab** | [`tracks/cinema-lab/`](tracks/cinema-lab/README.md) | 3D 쇼츠·트레일러·프로시저럴 연출 영상 자동화 | 스토리보드/카메라 트랙 스펙, FFmpeg 합성, Blender MCP(선택) | Talos PBR Sequencer 실시간 연출 + 결정론적 프레임 캡처 |
| **C. Twin Studio** | [`tracks/twin-studio/`](tracks/twin-studio/README.md) | 2D 도면/사진 → 실측 3D 공간 워크스루 & VR 투어 | 도면/공간 메타데이터 스키마, 투어 포인트·카메라 경로 명세 | 실측 3D 생성 + OpenXR VR 워크스루 |

---

## 문서 & 계약

- 통합 프로젝트 제안서 & 아키텍처: [`docs/proposal.md`](docs/proposal.md)
- Talos 얼리 액세스 수령 즉시 전환 체크리스트: [`docs/talos-access-checklist.md`](docs/talos-access-checklist.md)
- 공통 3D 씬·카메라·검증 스키마: [`shared/schemas/scene-spec.schema.json`](shared/schemas/scene-spec.schema.json)
- 에이전트 작업 규칙 & 가드레일: [`AGENTS.md`](AGENTS.md)

---

## 로컬 개발 환경 점검 (2026-12-30 기준)

- **준비 완료**: `git`, `gh`, `python3`, `node`/`npm`, `cargo`/`rustc`, `ffmpeg`
- **추후/선택 설치**:
  - **Talos Engine (Linux x64)**: `talosengine.ai` 얼리 액세스 초대 수령 후 설치 (~174MB)
  - **Blender + Blender MCP** *(트랙 B 고품질 에셋·오프라인 렌더 확장 시 선택 설치)*

---

## 로드맵

- **Phase 0 (진행 중 — 키 대기)**: 통합 모노레포 블루프린트, `scene-spec` 스키마·검증 CLI(`forge_ctl`), 트랙 A/B/C 샘플 스펙, 웹 프리뷰/FFmpeg 파이프라인 선구축
- **Phase 1 (키 수령 직후)**: Linux x64 Talos 설치 + `t3_mcp_server_update`로 Talos MCP 연동 + `scene-spec → .talos` 어댑터 구현
- **Phase 2 (자율 검증)**: Argus 스크린샷·물리 검증 + Headless 병렬 플레이테스트 + Maestro Zero-Trust 100점 독립 Audit 파이프라인 통합
- **Phase 3 (콘텐츠/배포)**: 플레이 가능한 Linux/Windows/Web 게임 빌드, Sequencer 기반 MP4 쇼츠 익스포트, 3D 공간 워크스루 데모 공개
