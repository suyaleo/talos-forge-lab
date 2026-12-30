# Track B — Cinema Lab (`tracks/cinema-lab/`)

코드 기반 3D 카메라 연출(`sequencer.keyframes`)과 로컬 `ffmpeg` 합성(+ 선택적 **Blender MCP** 3D 에셋 생성)으로 **실시간 3D 쇼츠·트레일러·데모 영상**을 자동 제작하는 트랙입니다.

## Phase 0 목표 (키 수령 전)
- 10초 세로형(`1080x1920`) / 가로형(`1920x1080`) 카메라 연출 스펙(`specs/orbit-teaser.scene.json`) 작성
- Web/Three.js 프리뷰 + `ffmpeg` 기반 프레임→MP4 합성 스크립트 검증
- *(선택)* Blender 설치 후 Blender MCP로 커스텀 glTF 에셋 생성 파이프라인 추가

## Phase 1+ 목표 (Talos 키 수령 후)
- Talos PBR 라이팅·프로시저럴 하늘/바다·Sequencer 타임라인으로 실시간 고화질 프레임 캡처
- 대본 → 3D 씬 → 프레임 덤프 → `ffmpeg` 오디오/자막 합성 일괄 자동화
