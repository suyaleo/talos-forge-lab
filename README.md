<img src="assets/icon.svg" width="64" height="64" alt="">

# talos-forge-lab

**Talos Engine 중심 AI-네이티브 3D 통합 실험실 (Umbrella Monorepo)** — 게임(**Game Forge**), 실시간 3D 영상·연출(**Cinema Lab**), 공간 디지털 트윈(**Twin Studio**) 3개 트랙을 하나의 공통 씬/에셋 계약(`shared/schemas/scene-spec.schema.json`) 아래 통합합니다.

> **현재 상태**: **Phase 0.5 완료 (Talos Engine 얼리 액세스 키 대기 중)**
> 초대 키 수령 전에도 즉시 개발·검증 가능한 **엔진 독립 씬 스펙·검증 CLI·오프라인 웹 3D 스튜디오 프리뷰어·FFmpeg 영상 파이프라인(MP4/GIF/릴 합성)·Blender MCP bpy 브리지**를 구축했고, 초대 키 수령 즉시 Talos MCP + Argus + Sequencer 어댑터만 연결합니다.

---

## 3대 통합 트랙 (A + B + C)

| 트랙 | 경로 | 목표 | Phase 0 선행 가능 작업 | Talos 키 수령 후 활성화 |
|---|---|---|---|---|
| **A. Game Forge** | [`tracks/game-forge/`](tracks/game-forge/README.md) | 자연어 기획 → 3D 미니게임 + 자동 플레이테스트 | 게임 스펙, 물리/규칙 계약, 웹/Three.js 프리뷰 어댑터 | `.talos` 씬 컴파일, TypeScript 런타임, Argus Headless 스웜 검증 |
| **B. Cinema Lab** | [`tracks/cinema-lab/`](tracks/cinema-lab/README.md) | 3D 쇼츠·트레일러·프로시저럴 연출 영상 자동화 | 스토리보드/카메라 트랙 스펙, FFmpeg 합성, Blender MCP(선택) | Talos PBR Sequencer 실시간 연출 + 결정론적 프레임 캡처 |
| **C. Twin Studio** | [`tracks/twin-studio/`](tracks/twin-studio/README.md) | 2D 도면/사진 → 실측 3D 공간 워크스루 & VR 투어 | 도면/공간 메타데이터 스키마, 투어 포인트·카메라 경로 명세 | 실측 3D 생성 + OpenXR VR 워크스루 |

---

## Phase 0 CLI — `forge_ctl` (Python stdlib + 시스템 `ffmpeg` 전용)

```bash
# 1) 3개 트랙 전체 스펙 검증 (공통 스키마 엄격 검증, 위반 시 exit 1)
python3 scripts/forge_ctl.py validate --all
python3 scripts/forge_ctl.py validate tracks/game-forge/specs/arena-dash.scene.json --json

# 2) 오프라인 단일 HTML 3D 스튜디오 프리뷰어 생성 (CDN 불필요·0 외부 URL)
#    Orbit(드래그/휠) + Free-Fly(WASD+Q/E, Shift 부스트, F 모드 토글), POI/앵커 텔레포트 패널,
#    엔티티 인스펙터(kind 필터·클릭 하이라이트), 그리드/XYZ축/와이어프레임/카메라 경로 스플라인 토글,
#    시퀀서 linear|smooth(Catmull-Rom) 보간 + 0.5x/1x/2x 배속 + 루프 토글, PNG 스냅샷, 날씨/안개 tint
python3 scripts/forge_ctl.py preview tracks/twin-studio/specs/studio-room.scene.json --out /tmp/studio-room.html

# 3) 시퀀서 카메라 키프레임 → 순수 Python 렌더(rotationDeg·그리드·날씨 tint 포함) → ffmpeg H.264/yuv420p MP4
#    --scale은 너비 기준(16..1920, 세로는 종횡비 유지): orbit-teaser(1080x1920 세로형) 기준
#    --scale 미지정 시 기본값 높이 480 → 270x480, --scale 480 → 480x852
python3 scripts/forge_ctl.py render-preview tracks/cinema-lab/specs/orbit-teaser.scene.json \
  --out /tmp/orbit-teaser.mp4 --scale 480 --max-frames 96          # 너비 480 → 480x852 (미지정 시 270x480)
python3 scripts/forge_ctl.py render-preview tracks/cinema-lab/specs/orbit-teaser.scene.json --out /tmp/x.mp4 --dry-run  # 실행 계획 JSON
#    Phase 0.5 확장: --interpolation linear|smooth, --crf 14..35, --overlay-hud(순수 Python 5x7 비트맵 HUD),
#    --audio-bed none|ambient|pulse(결정론적 lavfi 프로시저럴 AAC), --gif-out(2-pass palettegen/paletteuse GIF)
python3 scripts/forge_ctl.py render-preview tracks/cinema-lab/specs/orbit-teaser.scene.json \
  --out /tmp/teaser-full.mp4 --interpolation smooth --crf 18 --overlay-hud --audio-bed ambient --gif-out /tmp/teaser.gif

# 4) 2개 이상의 씬 스펙 → 정규화(해상도/FPS) → MP4 릴 자동 합성 (cut concat | fade xfade, HUD/AAC 선택)
python3 scripts/forge_ctl.py compose-reel \
  tracks/cinema-lab/specs/orbit-teaser.scene.json tracks/twin-studio/specs/studio-room.scene.json \
  --out /tmp/reel.mp4 --scale 480 --transition fade --transition-sec 0.5 --audio-bed pulse --overlay-hud

# 5) Blender MCP · bpy 브리지: 결정론적 standalone bpy 스크립트 생성 (동일 입력 → 바이트 동일, JSON 페이로드 주입 방지)
python3 scripts/forge_ctl.py blender-script tracks/cinema-lab/specs/orbit-teaser.scene.json \
  --out /tmp/orbit-teaser-bpy.py --engine cycles --samples 128 --render-out /tmp/frame.png --export-glb /tmp/scene.glb
python3 scripts/forge_ctl.py blender-mcp-plan tracks/cinema-lab/specs/orbit-teaser.scene.json --json  # MCP 실행 계획(예비검사·단계·scriptSha256)

# 6) Phase 1 Talos 전환용 결정론적 .talos IR + TypeScript 스캐폴드 (동일 입력 → 바이트 동일)
python3 scripts/forge_ctl.py compile-talos-stub tracks/game-forge/specs/arena-dash.scene.json --out /tmp/talos-stub/

# 테스트 (103건 = Phase 0 53건 + Phase 0.5 50건: 스키마 위반 거부, XSS 이스케이프, node --check JS 검증,
#  node DOM shim 카메라 모드(sequencer→orbit 드래그·F+W free-fly·KeyF auto-repeat 무시) 검증,
#  5x7 HUD 폰트/화이트 픽셀, Blender Y-up→Z-up 변환·KIND_COLORS 폴백·바이트 수,
#  mock bpy 전체 스크립트 실행(NameError·엔티티 루치·시퀀서 키프레임), 카메라 엔티티 비가림 렌더,
#  compose-reel --scale 경계, gif-out 임시파일 정리, --out/--gif-out 동일 경로 거부,
#  실제 MP4+AAC+GIF+릴 ffprobe 검증, 결정론적 bpy 스크립트(ast.parse+compile+코드 주입 퍼징),
#  상대경로/심볼릭 링크 원자적 쓰기, 적대적 퍼징)
python3 -m unittest discover -s tests -v
```

트랙별 샘플 스펙: [`tracks/game-forge/specs/arena-dash.scene.json`](tracks/game-forge/specs/arena-dash.scene.json) · [`tracks/cinema-lab/specs/orbit-teaser.scene.json`](tracks/cinema-lab/specs/orbit-teaser.scene.json) · [`tracks/twin-studio/specs/studio-room.scene.json`](tracks/twin-studio/specs/studio-room.scene.json)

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

- **Phase 0 (완료)**: 통합 모노레포 블루프린트, `scene-spec` 스키마·검증 CLI(`forge_ctl`), 트랙 A/B/C 샘플 스펙, 웹 프리뷰/FFmpeg 파이프라인 선구축
- **Phase 0.5 (완료 — 키 대기)**: 스튜디오급 오프라인 3D 프리뷰어(free-fly·텔레포트·인스펙터·와이어프레임·날씨), Blender MCP `bpy` 브리지(`blender-script`/`blender-mcp-plan`), FFmpeg 확장(Catmull-Rom 보간·비트맵 HUD·프로시저럴 AAC·GIF·`compose-reel` 멀티클립 릴)
- **Phase 1 (키 수령 직후)**: Linux x64 Talos 설치 + `t3_mcp_server_update`로 Talos MCP 연동 + `scene-spec → .talos` 어댑터 구현
- **Phase 2 (자율 검증)**: Argus 스크린샷·물리 검증 + Headless 병렬 플레이테스트 + Maestro Zero-Trust 100점 독립 Audit 파이프라인 통합
- **Phase 3 (콘텐츠/배포)**: 플레이 가능한 Linux/Windows/Web 게임 빌드, Sequencer 기반 MP4 쇼츠 익스포트, 3D 공간 워크스루 데모 공개
