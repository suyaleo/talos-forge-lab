# Track A — Game Forge (`tracks/game-forge/`)

AI 에이전트가 자연어 게임 기획서와 공통 `scene-spec.json`을 바탕으로 **플레이 가능한 3D 미니게임**을 제작하고, 자동 플레이테스트(Phase 1+ Argus / Headless 스웜)로 검증하는 트랙입니다.

## Phase 0 목표 (키 수령 전)
- 첫 미니게임 스펙(`specs/arena-dash.scene.json`) 정의: 스폰, 장애물, 목표 지점, `playtestAssertions`
- 엔진 독립 규칙 검증 및 Web/Three.js 프로토타입 프리뷰어 연결

## Phase 1+ 목표 (Talos 키 수령 후)
- `scene-spec.json → .talos` + TypeScript 플레이어 컨트롤러 생성
- Argus 결정론적 리플레이 & Headless 병렬 플레이테스트 자동 통과
- Linux/Windows 독립 실행 빌드 익스포트
