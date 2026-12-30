# AGENTS.md — `talos-forge-lab`

이 저장소는 **Talos Engine AI-네이티브 3D 통합 실험실(A: Game Forge · B: Cinema Lab · C: Twin Studio)**을 관리하는 T3OS Maestro-First 프로젝트입니다.

## Repository Layout
- `docs/proposal.md` — 3개 트랙 통합 제안서 및 아키텍처
- `docs/talos-access-checklist.md` — Talos 얼리 액세스 키 수령 후 설치·MCP 연결 런북
- `shared/schemas/*.schema.json` — 엔진 독립 3D 씬·카메라 시퀀서·Argus 검증 스키마 (**보호 영역**)
- `tracks/game-forge/` — 컨셉 A: AI 3D 미니게임 & 자동 플레이테스트
- `tracks/cinema-lab/` — 컨셉 B: 실시간 3D 연출·Blender MCP·FFmpeg 영상 파이프라인
- `tracks/twin-studio/` — 컨셉 C: 2D 도면/사진 → 실측 3D 워크스루·VR
- `scripts/` — (Phase 0 확장 예정) 스펙 검증·렌더·어댑터 CLI (Python stdlib 우선)
- `tests/` — (Phase 0 확장 예정) 스키마·CLI·파이프라인 자동화 테스트

## Verification Commands
변경 후 아래 기본 검증을 실행합니다 (Phase 0 테스트 추가 시 `unittest` 포함):
```bash
python3 -m json.tool shared/schemas/scene-spec.schema.json >/dev/null
git status -sb
```
*(테스트가 추가되면 `python3 -m unittest discover -s tests -v`를 필수 검증에 포함합니다.)*

## Guardrails
- **시크릿·초대 키 커밋 절대 금지**: Talos 얼리 액세스 초대 키, 라이선스 토큰, 개인 경로(`/home/...`), `.env` 파일은 절대 커밋하지 않습니다.
- **보호 영역 (`shared/schemas/`, `docs/talos-access-checklist.md`)**: 하위 호환성을 깨는 스키마 변경 전 Maestro 인간 승인 게이트를 거칩니다.
- **PR-Only & 100점 독립 Audit**: GitHub 리모트 연결 이후 `main` 직접 push 금지, 모든 기능 변경은 feature 브랜치 + PR + 독립 Auditor 100점 검증 통과 후 승인 머지합니다.
- **대용량 바이너리 방지**: 렌더링된 MP4/EXR, 대용량 텍스처/빌드 산출물은 `outputs/`·`build/`(gitignored)에 두고 저장소에 커밋하지 않습니다.
