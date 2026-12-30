# AGENTS.md — `talos-forge-lab`

이 저장소는 **Talos Engine AI-네이티브 3D 통합 실험실(A: Game Forge · B: Cinema Lab · C: Twin Studio)**을 관리하는 T3OS Maestro-First 프로젝트입니다.

## Repository Layout
- `docs/proposal.md` — 3개 트랙 통합 제안서 및 아키텍처
- `docs/talos-access-checklist.md` — Talos 얼리 액세스 키 수령 후 설치·MCP 연결 런북
- `shared/schemas/*.schema.json` — 엔진 독립 3D 씬·카메라 시퀀서·Argus 검증 스키마 (**보호 영역**)
- `tracks/game-forge/` — 컨셉 A: AI 3D 미니게임 & 자동 플레이테스트
- `tracks/cinema-lab/` — 컨셉 B: 실시간 3D 연출·Blender MCP·FFmpeg 영상 파이프라인
- `tracks/twin-studio/` — 컨셉 C: 2D 도면/사진 → 실측 3D 워크스루·VR
- `scripts/forge_ctl.py` — 엔진 독립 CLI: `validate` / `preview` / `render-preview` / `compile-talos-stub` / `blender-script` / `blender-mcp-plan` / `compose-reel` (Python stdlib + 시스템 `ffmpeg`)
- `scripts/forge_blender.py` — Phase 0.5 Blender `bpy` 브리지: 결정론적 standalone bpy 스크립트 생성(JSON 페이로드 주입 방지) + MCP 실행 계획
- `scripts/forge_ffmpeg.py` — Phase 0.5 멀티클립 릴 합성: 정규 해상도/FPS + cut/fade(xfade) + HUD/AAC
- `tracks/*/specs/*.scene.json` — 트랙별 실전 샘플 씬 스펙 (`validate --all` 대상)
- `tests/test_phase0.py` — Phase 0: 스키마 검증·XSS 이스케이프·MP4 렌더·결정론적 컴파일·적대적 퍼징 테스트 (53건)
- `tests/test_phase05.py` — Phase 0.5: 스튜디오 프리뷰어(node --check·DOM shim 카메라 동작·KeyF auto-repeat 무시)·bpy 브리지(ast.parse+주입 퍼징·Y-up 변환·mock bpy 전체 실행)·MP4/AAC/GIF/릴 ffprobe·5x7 HUD·결정론성·적대적 퍼징 테스트 (50건; 전체 103건 = Phase 0 53건 + Phase 0.5 50건)

## Verification Commands
변경 후 아래 검증을 모두 실행합니다 (커밋·푸시 전 필수 통과 기준):
```bash
python3 -m json.tool shared/schemas/scene-spec.schema.json >/dev/null
python3 -m unittest discover -s tests -v
python3 scripts/forge_ctl.py validate --all
git status -sb
```

## Guardrails
- **시크릿·초대 키 커밋 절대 금지**: Talos 얼리 액세스 초대 키, 라이선스 토큰, 개인 경로(`/home/...`), `.env` 파일은 절대 커밋하지 않습니다.
- **보호 영역 (`shared/schemas/`, `docs/talos-access-checklist.md`)**: 하위 호환성을 깨는 스키마 변경 전 Maestro 인간 승인 게이트를 거칩니다.
- **PR-Only & 100점 독립 Audit**: GitHub 리모트 연결 이후 `main` 직접 push 금지, 모든 기능 변경은 feature 브랜치 + PR + 독립 Auditor 100점 검증 통과 후 승인 머지합니다.
- **대용량 바이너리 방지**: 렌더링된 MP4/EXR, 대용량 텍스처/빌드 산출물은 `outputs/`·`build/`(gitignored)에 두고 저장소에 커밋하지 않습니다.
