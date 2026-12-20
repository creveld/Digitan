# Digitan Server

Arcaea 로컬 서버의 **융합 포크**입니다. 두 상용 프로젝트의 장점을 합친 결과물입니다.

- **베이스**: [Lost-MSth/Arcaea-server](https://github.com/Lost-MSth/Arcaea-server) v2.13.0.1 (Arcaea 7.1.0 대응, 최신 버그픽스 포함)
- **이식 원본**: `ArcaeaServerFork-main` (v2.12.1.16 기반 포크) 의 독자 기능

## 융합에 포함된 포크 기능

| 기능 | 위치 |
|---|---|
| **Lephon Nell 월드맵** (4단계 페이즈, 특수 스텝 `wall_impossible`/`special_lament_rain`/`wall_nell`) | `core/world.py`, `database/map_lephon_nell/`, `database/map/lephon_nell.json` |
| **인사이트 상태 머신** (`update_insight_state`, 3→5/4→6 전이, 캐릭터 72 연동) | `core/character.py`, `core/user.py` |
| **제출 토큰 재전송 멱등성** (코스/월드 점수 업로드 중복 방지, sha256 다이제스트) | `core/score.py`, `server/score.py` |
| **스토리/언락 카탈로그** (클라우드 세이브 전체 해제 확장) | `core/save.py`, `database/init/story.json` |
| **코스 카탈로그 메타데이터** (`is_bypass_purchases_allowed`, `requirement_not_met_hidden`, `is_fullfilled` 투영) | `core/course.py` |
| **SQLite 곡 파일 캐시** (`song_cache.db`, WAL) | `core/download.py` |
| **아이템** `MemoryBoostTicket`, `CustomBanner` | `core/item.py` |
| **JSON 설정 주입** (`ARCAEA_JSON_CONFIG_PATH`) | `main.py` |
| **오프라인 다운로드 복호화 도구** (AES-128-GCM) | `tools/download_file_codec.py` |
| **레거시 스토리 카탈로그 추출 도구** | `tools/import_story_catalog.py` |
| **호환성 테스트 스위트** (312개) | `tests/` |

## 원본에서 보존한 기능 (v2.13.0.1)

- Arcaea 7.1.0 대응, 신규 파트너/각성 형태
- 신형 포텐셜 시스템 (Best 10/50 가중치, 클리어 보너스)
- World Parallel 모드, Link Play 프로토콜 갱신
- nginx/S3 원격 다운로드, 분할 콘텐츠 번들, Gunicorn 배포
- 관리 API 다수, 월드 랭킹 스위치, 다수 버그픽스
- `_skill_stream_palette` (NENE & silky6 승리 보너스)

## 실행

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.py config.py   # 필요 시 수정
.venv/bin/python main.py
```

테스트:

```bash
.venv/bin/python -m unittest discover tests
```

## 융합 관련 주의

- **인사이트 및 Lephon Nell 구현은 포크 방식을 따릅니다** (포크가 더 세밀함).
- 테스트 스위트는 포크 기반(v2.12.1.16) 동작을 기대하므로, 원본 기반(v2.13.0.1)과 다른 부분에서 실패가 발생할 수 있습니다. 이는 융합 버그가 아닌 기반 차이입니다.
- 데이터베이스 스키마에 포크 테이블 5종이 추가되었습니다: `world_submission`, `course_submission`, `user_world_map`, `world_play_context`, `course_catalog_metadata`.

## 라이선스

[MIT](LICENSE) © Lost (원본), 융합 수정분은 동일 라이선스를 따릅니다.
