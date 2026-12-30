# Talos Engine 얼리 액세스 수령 후 활성화 체크리스트

> 현재 상태: **초대 키 대기 중** (`talosengine.ai` 신청 필요)  
> 초대 이메일/키가 도착하면 아래 순서대로 진행해 Phase 0 → Phase 1로 전환합니다.

---

## Step 1. 초대 신청 & 라이선스 확인
- [ ] `https://talosengine.ai`에서 Early Access 신청 완료
- [ ] Linux x64 요구사항 확인 (`glibc 2.30+` — 현재 호스트 Linux x64 확인 필요: `ldd --version`)
- [ ] 초대 키/토큰은 **절대 Git이나 채팅에 평문으로 남기지 않고** T3OS `request_secret` 또는 로컬 환경변수로만 보관

## Step 2. Talos Hub / Editor 설치 (Linux x64, ~174MB)
- [ ] 공식 배포판 다운로드 및 설치
- [ ] 헤드리스 CLI / 빌드 스모크 테스트 (<1초 빌드 동작 확인)

## Step 3. T3OS MCP 서버 연결 (반드시 `t3_mcp_server_update` 사용)
- [ ] Maestro 또는 `talos-forge-lab` 리더에서 `t3_mcp_server_update`로 프로젝트 전용 Talos MCP 서버 등록 (`settings.json` 직접 수정 금지)
- [ ] MCP 도구 노출 확인 (씬 CRUD, TypeScript 빌드, Argus 스크린샷/물리 조회, Headless 플레이테스트)

## Step 4. Phase 0 스펙 → Talos 어댑터 연결
- [ ] `shared/schemas/scene-spec.schema.json`을 읽는 `scene-spec → .talos` 변환기 구현
- [ ] 3개 트랙 샘플 스펙을 Talos에서 첫 실행:
  - `tracks/game-forge/` — Argus 자동 플레이테스트 통과 확인
  - `tracks/cinema-lab/` — Sequencer 카메라 트랙 프레임 캡처 + `ffmpeg` MP4 생성 확인
  - `tracks/twin-studio/` — 실측 3D 워크스루 로드 확인

## Step 5. (선택) Blender MCP 연동 (Track B 에셋 확장)
- [ ] 필요 시 호스트에 Blender 설치 (`sudo apt install blender` 또는 공식 tarball)
- [ ] Blender MCP 서버를 `t3_mcp_server_update`로 등록해 `assets/*.glb` 제작 파이프라인 연결
