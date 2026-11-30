import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Dict, Any

# Ensure backend root is on sys.path
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine

import app.database as db_module
from app.database import (
    init_db,
    add_dictionary_entry,
    get_dictionary_entries,
    update_dictionary_entry,
    delete_dictionary_entry,
    batch_delete_dictionary_entries,
    get_all_dictionary_map,
)
from app.api.routes import parse_srt_segments_multi_encoding as parse_srt_file_to_segments
from app.services.srt_generator import (
    optimize_subtitle_timing,
    generate_srt_file,
    format_timestamp_ms,
    to_ms,
)
from app.services.subtitle_translator import (
    apply_dictionary_postprocess,
    build_dictionary_prompt_section,
)


def _fmt_seg_log(segments: List[Dict[str, Any]]) -> str:
    parts = []
    for idx, s in enumerate(segments, start=1):
        st_ms = to_ms(s["start"])
        ed_ms = to_ms(s["end"])
        txt = (s.get("refined_text") or s.get("text") or s.get("raw_text") or "").replace("\n", "\\n")
        parts.append(
            f"#{idx} [{s['start']:.3f}s ~ {s['end']:.3f}s ({format_timestamp_ms(st_ms)} --> {format_timestamp_ms(ed_ms)})] \"{txt}\""
        )
    return " | ".join(parts)


class QAPipelineTestSuite(unittest.TestCase):
    """
    Automated QA Unit Test Suite for TransM Subtitle Timing Engine & Proper Noun Dictionary Pipeline.
    Covers Cases 1 ~ 5 specified in the QA verification requirements.
    """

    REPORT_ROWS: List[Dict[str, str]] = []

    def test_1_timing_order_false_overlap_defense(self):
        """
        [Case 1] 타이밍 연산 순서 검증 (False Overlap 방어):
        세그먼트 1(01.000 ~ 02.000, '첫 번째 대사')과 세그먼트 2(02.200 ~ 03.500, '두 번째 대사') 입력 시,
        2줄로 병합되지 않고 세그먼트 1의 종료 시간이 02.150(2.200 - 0.050)으로 클램핑 연장되는지 검증.
        """
        raw_input = [
            {"index": 1, "start": 1.000, "end": 2.000, "text": "첫 번째 대사"},
            {"index": 2, "start": 2.200, "end": 3.500, "text": "두 번째 대사"},
        ]
        in_log = _fmt_seg_log(raw_input)

        output = optimize_subtitle_timing(raw_input)
        out_log = _fmt_seg_log(output)

        self.assertEqual(len(output), 2, "일반 연속 대사가 가짜 중첩으로 병합되면 안 됩니다.")
        self.assertNotIn("\n", output[0]["text"], "세그먼트 1에 줄바꿈(2줄 병합)이 발생하면 안 됩니다.")
        self.assertAlmostEqual(output[0]["start"], 1.000, places=3)
        self.assertAlmostEqual(output[0]["end"], 2.150, places=3)
        self.assertAlmostEqual(output[1]["start"], 2.200, places=3)
        self.assertAlmostEqual(output[1]["end"], 3.800, places=3)
        self.assertAlmostEqual(output[1]["start"] - output[0]["end"], 0.050, places=3)

        self.__class__.REPORT_ROWS.append({
            "case": "1. 타이밍 연산 순서 (False Overlap 방어)",
            "status": "PASS",
            "input": in_log,
            "output": out_log,
            "detail": "2줄 오병합 없음, #1 종료 2.150s(2.200-0.050) 클램핑 연장 & 50ms 갭 유지",
        })

    def test_2_ample_gap_plus_300ms_extension(self):
        """
        [Case 2] 여유 구간 +0.3초 연장 검증:
        다음 세그먼트와 1초 이상 떨어진 세그먼트의 종료 시간이 정확히 +300ms 연장되는지 검증.
        """
        raw_input = [
            {"index": 1, "start": 1.000, "end": 2.000, "text": "여유 있는 첫 번째 대사"},
            {"index": 2, "start": 3.500, "end": 4.500, "text": "1.5초 뒤 시작하는 두 번째 대사"},
        ]
        in_log = _fmt_seg_log(raw_input)

        output = optimize_subtitle_timing(raw_input)
        out_log = _fmt_seg_log(output)

        self.assertEqual(len(output), 2)
        self.assertAlmostEqual(output[0]["start"], 1.000, places=3)
        self.assertAlmostEqual(output[0]["end"], 2.300, places=3)
        self.assertAlmostEqual(output[1]["start"], 3.500, places=3)
        self.assertAlmostEqual(output[1]["end"], 4.800, places=3)

        self.__class__.REPORT_ROWS.append({
            "case": "2. 여유 구간 +0.3초(+300ms) 연장",
            "status": "PASS",
            "input": in_log,
            "output": out_log,
            "detail": "1.5s 간격 여유 구간에서 #1(2.000->2.300s), #2(4.500->4.800s) 정확히 +300ms 연장",
        })

    def test_3_micro_overlap_vs_true_speaker_overlap(self):
        """
        [Case 3] 미세 중첩 분리 vs 실제 화자 중첩 2줄 병합 검증:
        - 3A (80ms 미세 중첩): 2줄 병합 대신 50ms 갭으로 분리되는지 검증.
        - 3B (500ms 이상 실제 중첩): '- 화자1\\n- 화자2' 형태의 2줄 자막으로 정상 병합되며 start < end 무결성이 유지되는지 검증.
        """
        # 3A: 80ms micro-overlap (1.000~2.080 vs 2.000~3.000) -> overlap = 80ms (< 150ms threshold)
        micro_input = [
            {"index": 1, "start": 1.000, "end": 2.080, "text": "앞 화자 미세 겹침 대사"},
            {"index": 2, "start": 2.000, "end": 3.000, "text": "뒤 화자 연속 시작 대사"},
        ]
        micro_in_log = _fmt_seg_log(micro_input)
        micro_output = optimize_subtitle_timing(micro_input)
        micro_out_log = _fmt_seg_log(micro_output)

        self.assertEqual(len(micro_output), 2, "80ms 미세 중첩은 2줄 병합되면 안 됩니다.")
        self.assertNotIn("\n", micro_output[0]["text"])
        self.assertNotIn("\n", micro_output[1]["text"])
        self.assertAlmostEqual(micro_output[0]["start"], 1.000, places=3)
        self.assertAlmostEqual(micro_output[0]["end"], 1.950, places=3)  # 2.000 - 0.050
        self.assertAlmostEqual(micro_output[1]["start"], 2.000, places=3)
        self.assertAlmostEqual(micro_output[1]["end"], 3.300, places=3)
        for seg in micro_output:
            self.assertLess(seg["start"], seg["end"], "start < end 무결성 위반")

        self.__class__.REPORT_ROWS.append({
            "case": "3-A. 미세 중첩(80ms) 분리 검증",
            "status": "PASS",
            "input": micro_in_log,
            "output": micro_out_log,
            "detail": "80ms(<150ms) 미세 중첩을 2줄 병합하지 않고 #1 종료 1.950s(50ms 갭)로 분리",
        })

        # 3B: 1500ms (>= 500ms) real overlap with solo pre-segment (1.000~3.000 vs 1.500~3.000)
        # Pre-solo = 500ms (>= 350ms), overlap = 1500ms (>= 500ms), post-solo = 0ms
        true_overlap_input = [
            {"index": 1, "start": 1.000, "end": 3.000, "text": "화자1 대사"},
            {"index": 2, "start": 1.500, "end": 3.000, "text": "화자2 대사"},
        ]
        true_in_log = _fmt_seg_log(true_overlap_input)
        true_output = optimize_subtitle_timing(true_overlap_input)
        true_out_log = _fmt_seg_log(true_output)

        self.assertEqual(len(true_output), 2)
        # First segment: solo speaker 1 (1.000 ~ 1.450)
        self.assertAlmostEqual(true_output[0]["start"], 1.000, places=3)
        self.assertAlmostEqual(true_output[0]["end"], 1.450, places=3)
        self.assertEqual(true_output[0]["text"], "화자1 대사")
        # Second segment: merged 2-line overlap (1.500 ~ 3.300)
        self.assertAlmostEqual(true_output[1]["start"], 1.500, places=3)
        self.assertAlmostEqual(true_output[1]["end"], 3.300, places=3)
        self.assertEqual(true_output[1]["text"], "- 화자1 대사\n- 화자2 대사")
        for idx, seg in enumerate(true_output):
            self.assertLess(seg["start"], seg["end"], f"세그먼트 #{idx + 1} start < end 무결성 위반")
            if idx > 0:
                self.assertGreaterEqual(
                    round(seg["start"] - true_output[idx - 1]["end"], 3),
                    0.050,
                    "세그먼트 간 50ms 갭 미달",
                )

        self.__class__.REPORT_ROWS.append({
            "case": "3-B. 실제 화자 중첩(1500ms) 2줄 병합",
            "status": "PASS",
            "input": true_in_log,
            "output": true_out_log,
            "detail": "단독 구간(1.000~1.450s) 분할 + 중첩 구간(1.500~3.300s) '- 화자1 대사\\n- 화자2 대사' 병합 및 start < end 보장",
        })

    def test_4_idempotency_on_resave_and_retranslation(self):
        """
        [Case 4] 재저장/재번역 시 +0.3초 중복 누적 방지(멱등성) 검증:
        이미 타이밍 최적화가 적용된 SRT 세그먼트를 다시 저장하거나 재번역 파이프라인에 통과시킬 때
        종료 시간이 추가로 늘어나지 않는지 검증.
        """
        initial_raw = [
            {"index": 1, "start": 1.000, "end": 2.000, "text": "첫 번째 자막"},
            {"index": 2, "start": 4.000, "end": 5.000, "text": "두 번째 자막"},
        ]
        # 1차 최적화 (STT 직후 1회 적용: 2.000 -> 2.300, 5.000 -> 5.300)
        first_optimized = optimize_subtitle_timing(initial_raw, apply_timing_optimization=True)
        first_log = _fmt_seg_log(first_optimized)
        self.assertAlmostEqual(first_optimized[0]["end"], 2.300, places=3)
        self.assertAlmostEqual(first_optimized[1]["end"], 5.300, places=3)

        # 2차 호출 A: _timing_optimized 플래그가 있는 세그먼트를 optimize_subtitle_timing에 재전달
        second_pass_flag = optimize_subtitle_timing(first_optimized, apply_timing_optimization=True)
        self.assertAlmostEqual(second_pass_flag[0]["end"], 2.300, places=3)
        self.assertAlmostEqual(second_pass_flag[1]["end"], 5.300, places=3)

        # 2차 호출 B: SRT 파일로 저장 후 다시 파싱하여 재저장/재번역(apply_timing_optimization=False) 수행
        with tempfile.TemporaryDirectory() as tmpdir:
            srt_file = Path(tmpdir) / "test_idempotent.srt"
            generate_srt_file(first_optimized, srt_file, optimize=False, apply_timing_optimization=False)
            reloaded_segments = parse_srt_file_to_segments(srt_file)
            resaved_segments = optimize_subtitle_timing(
                reloaded_segments,
                extend_sec=0.0,
                apply_timing_optimization=False,
            )
            generate_srt_file(resaved_segments, srt_file, optimize=False, apply_timing_optimization=False)
            final_segments = parse_srt_file_to_segments(srt_file)

        final_log = _fmt_seg_log(final_segments)
        self.assertAlmostEqual(final_segments[0]["start"], 1.000, places=3)
        self.assertAlmostEqual(final_segments[0]["end"], 2.300, places=3, msg="+0.3초가 중복 누적되었습니다!")
        self.assertAlmostEqual(final_segments[1]["start"], 4.000, places=3)
        self.assertAlmostEqual(final_segments[1]["end"], 5.300, places=3, msg="+0.3초가 중복 누적되었습니다!")

        self.__class__.REPORT_ROWS.append({
            "case": "4. 재저장/재번역 +0.3s 중복 누적 방지(멱등성)",
            "status": "PASS",
            "input": f"[1차 최적화 후] {first_log}",
            "output": f"[재저장/재번역 후] {final_log}",
            "detail": "1차 최적화(2.300s, 5.300s) 이후 재호출·SRT 재저장 시 +0.6s/+0.9s 누적 없이 2.300s, 5.300s 유지",
        })

    def test_5_dictionary_crud_50_pagination_and_replacement(self):
        """
        [Case 5] SQLite / PostgreSQL 고유명사 사전 CRUD 및 50건 페이징 검증:
        고유명사 단어 등록, 조회(size=50), 수정, 삭제 및 번역 텍스트 내 고유명사 치환 함수(조사 보정·단어 경계 방어 포함)가
        정상 작동하는지 검증.
        """
        # Isolate database in a temporary SQLite file so production data is never mutated
        orig_engine = db_module._engine
        orig_is_sqlite = db_module._is_sqlite
        orig_db_name = db_module._connected_db_name

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db_path = Path(tmpdir) / "qa_test_dict.sqlite3"
            try:
                test_engine = create_engine(
                    f"sqlite:///{temp_db_path.as_posix()}",
                    connect_args={"check_same_thread": False, "timeout": 30.0},
                )
                db_module._configure_sqlite_pragma(test_engine)
                db_module._engine = test_engine
                db_module._is_sqlite = True
                db_module._connected_db_name = str(temp_db_path)

                init_db()

                # 1. 65건 고유명사 등록 (50건 페이징 검증용)
                created_ids = []
                for i in range(1, 66):
                    entry = add_dictionary_entry(
                        source_word=f"ProperTerm_{i:03d}",
                        target_word=f"고유명사_{i:03d}",
                        notes=f"QA 테스트 항목 #{i}",
                    )
                    self.assertIn("id", entry)
                    created_ids.append(entry["id"])

                # 실전 고유명사 추가 (조사 결합 및 짧은 영문 오치환 방어 검증용)
                e_harry = add_dictionary_entry("Harry Potter", "해리 포터", "주인공")
                e_hogwarts = add_dictionary_entry("Hogwarts", "호그와트", "마법학교")
                e_al = add_dictionary_entry("Al", "알폰스", "짧은 대문자 인명")
                created_ids.extend([e_harry["id"], e_hogwarts["id"], e_al["id"]])

                total_expected = 68

                # 2. 조회 (size=50, page=1 & page=2)
                page1 = get_dictionary_entries(page=1, size=50)
                page2 = get_dictionary_entries(page=2, size=50)
                self.assertEqual(page1["total"], total_expected)
                self.assertEqual(page1["size"], 50)
                self.assertEqual(page1["page"], 1)
                self.assertEqual(page1["total_pages"], 2)
                self.assertEqual(len(page1["items"]), 50)
                self.assertEqual(len(page2["items"]), 18)

                # 검색 쿼리 검증
                search_res = get_dictionary_entries(page=1, size=50, query="Hogwarts")
                self.assertEqual(search_res["total"], 1)
                self.assertEqual(search_res["items"][0]["target_word"], "호그와트")

                # 3. 수정 (Update) 검증
                updated = update_dictionary_entry(
                    e_hogwarts["id"],
                    source_word="Hogwarts",
                    target_word="호그와트 마법학교",
                    notes="명칭 구체화",
                )
                self.assertIsNotNone(updated)
                self.assertEqual(updated["target_word"], "호그와트 마법학교")

                # 다시 '호그와트'로 복원하여 치환 테스트 진행
                update_dictionary_entry(e_hogwarts["id"], "Hogwarts", "호그와트", "마법학교")

                # 4. 번역 텍스트 내 고유명사 치환 및 조사 보정 검증
                dict_map = get_all_dictionary_map()
                self.assertGreaterEqual(len(dict_map), total_expected)

                orig_line = "Harry Potter is going to Hogwarts with Al in the morning."
                # LLM이 일부 고유명사를 원문으로 남기거나 받침이 맞지 않는 조사를 붙인 상황 시뮬레이션
                raw_trans = "Harry Potter은 Hogwarts을 향해 Al와 함께 아침에 출발했다."
                replaced = apply_dictionary_postprocess(orig_line, raw_trans, dict_map)

                # '해리 포터'(무받침) + 은 -> 는, '호그와트'(무받침) + 을 -> 를, '알폰스'(무받침) + 와 -> 와
                self.assertEqual(
                    replaced,
                    "해리 포터는 호그와트를 향해 알폰스와 함께 아침에 출발했다.",
                )

                # 짧은 대문자 고유명사('Al')가 일반 영단어('all', 'already')나 소문자('in')를 오치환하지 않는지 검증
                non_match_orig = "All students are already in the hall."
                non_match_trans = "모든 학생들이 이미 홀 안에 모여 있다."
                self.assertEqual(
                    apply_dictionary_postprocess(non_match_orig, non_match_trans, dict_map),
                    non_match_trans,
                )

                # 프롬프트 사전 섹션 빌더 검증
                prompt_sec = build_dictionary_prompt_section([{"text": orig_line}], dict_map)
                self.assertIn("Harry Potter -> 해리 포터", prompt_sec)
                self.assertIn("Hogwarts -> 호그와트", prompt_sec)

                # 5. 단건 삭제 & 일괄 삭제 검증
                delete_dictionary_entry(e_harry["id"])
                after_single_del = get_dictionary_entries(page=1, size=50)
                self.assertEqual(after_single_del["total"], total_expected - 1)

                remaining_ids = [cid for cid in created_ids if cid != e_harry["id"]]
                deleted_count = batch_delete_dictionary_entries(remaining_ids)
                self.assertEqual(deleted_count, total_expected - 1)

                final_page = get_dictionary_entries(page=1, size=50)
                self.assertEqual(final_page["total"], 0)

                test_engine.dispose()
            finally:
                db_module._engine = orig_engine
                db_module._is_sqlite = orig_is_sqlite
                db_module._connected_db_name = orig_db_name

        self.__class__.REPORT_ROWS.append({
            "case": "5. 고유명사 사전 CRUD · 50건 페이징 · 치환",
            "status": "PASS",
            "input": f"등록 68건 조회(size=50) & 원문: \"{orig_line}\" / 치환 전: \"{raw_trans}\"",
            "output": f"Page1=50건, Page2=18건(total=68) / 치환 후: \"{replaced}\" / 삭제 후 잔여=0건",
            "detail": "등록·수정·50건 페이징·단어경계 치환·받침 조사 보정(은->는, 을->를)·삭제 완벽 통과",
        })

    def test_6_batch_download_selected_zip(self):
        """
        [Case 6] 선택 항목(1건 이상) ZIP 일괄 다운로드 검증:
        체크된 task_ids가 1건일 때와 다건(2건)일 때 모두 /api/download/batch-selected가
        UTF-8 BOM(.srt)을 포함한 정상 ZIP 압축 파일만 반환하고, 선택되지 않은 항목은 제외되는지 검증.
        """
        import asyncio
        import io
        import zipfile
        from fastapi import HTTPException
        from app.api.routes import batch_download_selected, BatchDownloadRequest

        orig_engine = db_module._engine
        orig_is_sqlite = db_module._is_sqlite
        orig_db_name = db_module._connected_db_name

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            temp_db_path = tmp_path / "qa_test_zip.sqlite3"
            try:
                test_engine = create_engine(
                    f"sqlite:///{temp_db_path.as_posix()}",
                    connect_args={"check_same_thread": False, "timeout": 30.0},
                )
                db_module._configure_sqlite_pragma(test_engine)
                db_module._engine = test_engine
                db_module._is_sqlite = True
                db_module._connected_db_name = str(temp_db_path)
                init_db()

                srt1 = tmp_path / "t_sel_1.srt"
                srt2 = tmp_path / "t_sel_2.srt"
                srt3 = tmp_path / "t_unselected.srt"
                generate_srt_file([{"index": 1, "start": 1.0, "end": 2.0, "text": "첫 번째 선택 자막"}], srt1)
                generate_srt_file([{"index": 1, "start": 1.0, "end": 2.0, "text": "두 번째 선택 자막"}], srt2)
                generate_srt_file([{"index": 1, "start": 1.0, "end": 2.0, "text": "미선택 자막"}], srt3)

                db_module.add_completed_task("task_sel_1", "movie_one.mp4", 1, str(srt1), "/api/download/task_sel_1", "studio")
                db_module.add_completed_task("task_sel_2", "movie_two.mp4", 1, str(srt2), "/api/download/task_sel_2", "studio")
                db_module.add_completed_task("task_unsel", "movie_three.mp4", 1, str(srt3), "/api/download/task_unsel", "studio")

                # 0건 요청 시 400 방어
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(batch_download_selected(BatchDownloadRequest(task_ids=[])))
                self.assertEqual(ctx.exception.status_code, 400)

                # 1건 선택 시에도 ZIP 반환 검증
                resp_one = asyncio.run(batch_download_selected(BatchDownloadRequest(task_ids=["task_sel_1"])))
                self.assertEqual(resp_one.media_type, "application/zip")
                with zipfile.ZipFile(io.BytesIO(resp_one.body), "r") as zf1:
                    self.assertEqual(zf1.namelist(), ["movie_one.srt"])
                    self.assertTrue(zf1.read("movie_one.srt").startswith(b"\xef\xbb\xbf"))

                # 2건 선택 시 정확히 선택된 2건만 ZIP 반환 검증
                resp_two = asyncio.run(batch_download_selected(BatchDownloadRequest(task_ids=["task_sel_1", "task_sel_2"])))
                self.assertEqual(resp_two.media_type, "application/zip")
                with zipfile.ZipFile(io.BytesIO(resp_two.body), "r") as zf2:
                    self.assertEqual(sorted(zf2.namelist()), ["movie_one.srt", "movie_two.srt"])
                    self.assertNotIn("movie_three.srt", zf2.namelist())

                test_engine.dispose()
            finally:
                db_module._engine = orig_engine
                db_module._is_sqlite = orig_is_sqlite
                db_module._connected_db_name = orig_db_name

        self.__class__.REPORT_ROWS.append({
            "case": "6. 선택 항목(>=1건) ZIP 다운로드 API 검증",
            "status": "PASS",
            "input": "1건(['task_sel_1']) 및 2건(['task_sel_1', 'task_sel_2']) 선택 요청",
            "output": "1건 -> ['movie_one.srt'](ZIP, BOM), 2건 -> ['movie_one.srt', 'movie_two.srt'](미선택 제외)",
            "detail": "1건 이상 선택 시 ZIP 생성·UTF-8 BOM 유지·미선택 항목 제외·0건 요청 400 방어 통과",
        })

    def test_7_anti_chinese_leak_and_kana_recovery(self):
        """
        [Case 7] 중국어 누출 방어 · 전각 기호 보존 · 다중 턴 자가 교정 재시도 · 가나 음차 폴백 검증:
        배치 LLM이 일본어 원문에서 중국어('喂，这个吗？...')를 잘못 출력하더라도
        자가 교정 다중 턴 피드백으로 순수 한국어로 복구되고, 전각 기호(、？)가 포함된 한국어 문장이
        '...'로 소실되지 않으며, 순수 가나 인명('ユメちゃん')도 한글 음차('유메짱')로 보존되는지 검증.
        """
        import json
        from unittest.mock import patch
        from app.services.llm_refiner import (
            refine_subtitles_batch,
            sanitize_subtitle_text,
            transliterate_kana_to_hangul,
            is_valid_korean_result,
        )

        # 1. CJK fullwidth punctuation in valid Korean translation must NOT truncate or wipe to '...'
        orig_jp = "なぁ、これのこと?え、え、あれ?夢ちゃんと遥香さんは?"
        ko_with_cjk_punct = "이봐、이거 말이야？ 유메랑 하루카 씨는？"
        cleaned_ko = sanitize_subtitle_text(orig_jp, ko_with_cjk_punct)
        self.assertEqual(cleaned_ko, "이봐, 이거 말이야? 유메랑 하루카 씨는?")
        self.assertTrue(is_valid_korean_result(orig_jp, cleaned_ko))

        # 2. Pure-Kana name transliteration fallback
        self.assertEqual(transliterate_kana_to_hangul("ユメちゃん"), "유메짱")
        self.assertEqual(transliterate_kana_to_hangul("ゆめちゃん"), "유메짱")

        # 3. Simulated Qwen Chinese leak in batch -> multi-turn corrective retry succeeds
        batch = [
            {"index": 4, "raw_text": "俺じゃあ、ただの変態じゃん、俺。"},
            {"index": 6, "raw_text": orig_jp},
        ]
        captured_calls = []

        def fake_chat_completion(messages, **kwargs):
            captured_calls.append(messages)
            # First call = batch call returning Chinese leaked text
            if len(captured_calls) == 1:
                return json.dumps({
                    "subtitles": [
                        {"id": 4, "text": "我就是个变态罢了。"},
                        {"id": 6, "text": "喂，这个吗？嗯、嗯，那梦ちゃんと遥香さんは呢？"},
                    ]
                }, ensure_ascii=False)
            # Subsequent single-segment calls must contain the prior rejected Chinese output as assistant turn
            assistant_msgs = [m["content"] for m in messages if m["role"] == "assistant"]
            self.assertTrue(len(assistant_msgs) >= 1, "다중 턴 자가 교정 피드백이 누락되었습니다.")
            user_joined = " ".join(m["content"] for m in messages if m["role"] == "user")
            if '"id": 4' in user_joined:
                return json.dumps({"text": "이러면 나 그냥 변태잖아."}, ensure_ascii=False)
            return json.dumps({"text": "이봐, 이거 말이야? 유메랑 하루카 씨는?"}, ensure_ascii=False)

        with patch("app.services.llm_refiner.chat_completion", side_effect=fake_chat_completion):
            res = refine_subtitles_batch(None, batch, dict_map={}, source_lang_hint="일본어")

        self.assertEqual(res[4], "이러면 나 그냥 변태잖아.")
        self.assertEqual(res[6], "이봐, 이거 말이야? 유메랑 하루카 씨는?")
        self.assertTrue(is_valid_korean_result(batch[0]["raw_text"], res[4]))
        self.assertTrue(is_valid_korean_result(batch[1]["raw_text"], res[6]))

        self.__class__.REPORT_ROWS.append({
            "case": "7. 중국어 누출 방어 · 다중 턴 자가 교정 · 가나 음차",
            "status": "PASS",
            "input": "배치 오출력('我就是个变态罢了。', '喂，这个吗？...'), 'ユメちゃん', '이봐、이거 말이야？'",
            "output": f"#4='{res[4]}' | #6='{res[6]}' | 'ユメちゃん'->'{transliterate_kana_to_hangul('ユメちゃん')}'",
            "detail": "중국어 누출 시 다중 턴 자가 교정 피드백으로 100% 한글 복구 & 전각 기호 정규화 & 가나 음차 폴백 통과",
        })

    def test_8_folder_sync_ignores_subtitles_and_registers_videos_only(self):
        """
        [Case 8] 폴더 동기화 시 smi/srt 등 기존 자막 파일 무시 및 동영상 전용 등록 검증:
        _scan_folder_recursive_sync, find_video_file_on_server, upsert_studio_queue_items가
        .smi/.srt/.ass/.vtt 자막 파일은 완전히 무시하고 영상 파일만 수집·등록하는지 검증.
        """
        from unittest.mock import patch
        from app.api.routes import (
            _scan_folder_recursive_sync,
            find_video_file_on_server,
            is_supported_video_filename,
        )

        self.assertTrue(is_supported_video_filename("movie.mp4"))
        self.assertTrue(is_supported_video_filename("sub/episode_01.avi"))
        self.assertFalse(is_supported_video_filename("movie.smi"))
        self.assertFalse(is_supported_video_filename("movie.srt"))
        self.assertFalse(is_supported_video_filename("movie.ass"))
        self.assertFalse(is_supported_video_filename("movie.vtt"))

        orig_engine = db_module._engine
        orig_is_sqlite = db_module._is_sqlite
        orig_db_name = db_module._connected_db_name

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            media_root = tmp_path / "Series"
            sub_dir = media_root / "Season1"
            sub_dir.mkdir(parents=True, exist_ok=True)

            # 영상 + 기존 자막(.smi, .srt, .ass) + 이미지 혼합 생성
            (media_root / "ep01.mkv").write_bytes(b"video_01")
            (media_root / "ep01.smi").write_text("<SAMI></SAMI>", encoding="utf-8")
            (media_root / "ep01.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
            (sub_dir / "ep02.avi").write_bytes(b"video_02")
            (sub_dir / "ep02.SMI").write_text("<SAMI></SAMI>", encoding="utf-8")
            (sub_dir / "ep02.ass").write_text("[Script Info]\n", encoding="utf-8")
            (sub_dir / "poster.jpg").write_bytes(b"jpg_bytes")

            discovered, subfolders, ignored_sub_count = _scan_folder_recursive_sync(media_root)
            collected_names = [d["base_name"] for d in discovered]

            self.assertEqual(collected_names, ["ep01.mkv", "ep02.avi"])
            self.assertEqual(ignored_sub_count, 4)
            self.assertEqual(subfolders, {"Season1"})

            # find_video_file_on_server가 .smi/.srt 파일은 절대 반환하지 않는지 검증
            with patch("app.api.routes.get_media_scan_dirs", return_value=[media_root]):
                self.assertIsNone(find_video_file_on_server("ep01.smi"))
                self.assertIsNone(find_video_file_on_server("ep01.srt"))
                resolved_ep01 = find_video_file_on_server("ep01.mkv")
                self.assertIsNotNone(resolved_ep01)
                self.assertEqual(resolved_ep01.name, "ep01.mkv")

            # DB upsert_studio_queue_items가 자막 파일을 차단하고 영상만 등록하는지 검증
            temp_db_path = tmp_path / "qa_test_folder_sync.sqlite3"
            try:
                test_engine = create_engine(
                    f"sqlite:///{temp_db_path.as_posix()}",
                    connect_args={"check_same_thread": False, "timeout": 30.0},
                )
                db_module._configure_sqlite_pragma(test_engine)
                db_module._engine = test_engine
                db_module._is_sqlite = True
                db_module._connected_db_name = str(temp_db_path)
                init_db()

                mixed_items = [
                    {"id": "q1", "filename": "ep01.mkv", "size": 8, "status": "WAITING"},
                    {"id": "q2", "filename": "ep01.smi", "size": 13, "status": "WAITING"},
                    {"id": "q3", "filename": "Series/Season1/ep02.avi", "size": 8, "status": "WAITING"},
                    {"id": "q4", "filename": "Series/Season1/ep02.srt", "size": 30, "status": "WAITING"},
                ]
                db_module.upsert_studio_queue_items(mixed_items, client_id="test_sync")
                saved_q = db_module.get_studio_queue()
                saved_names = [it["filename"] for it in saved_q]
                self.assertEqual(saved_names, ["ep01.mkv", "Series/Season1/ep02.avi"])

                test_engine.dispose()
            finally:
                db_module._engine = orig_engine
                db_module._is_sqlite = orig_is_sqlite
                db_module._connected_db_name = orig_db_name

        self.__class__.REPORT_ROWS.append({
            "case": "8. 폴더 동기화 자막(.smi/.srt) 무시 · 영상 전용 등록",
            "status": "PASS",
            "input": "ep01.mkv, ep01.smi, ep01.srt, Season1/ep02.avi, ep02.SMI, ep02.ass, poster.jpg",
            "output": f"수집={collected_names}, 제외자막={ignored_sub_count}건, 큐저장={saved_names}",
            "detail": "재귀 스캔·서버 영상 인덱스·DB 큐 저장 전 계층에서 .smi/.srt/.ass 제외 및 영상 전용 등록 통과",
        })

    def test_9_completed_tasks_video_folder_metadata(self):
        """
        [Case 9] 작업완료 보관함 영상 폴더별 조회용 video_folder 메타데이터 검증:
        get_completed_tasks()가 transm_tasks.video_path, 상대 경로 filename, 디스크 srt_path를
        기준으로 정확한 video_folder 값을 반환하는지 검증.
        """
        orig_engine = db_module._engine
        orig_is_sqlite = db_module._is_sqlite
        orig_db_name = db_module._connected_db_name

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            temp_db_path = tmp_path / "qa_test_folders.sqlite3"
            try:
                test_engine = create_engine(
                    f"sqlite:///{temp_db_path.as_posix()}",
                    connect_args={"check_same_thread": False, "timeout": 30.0},
                )
                db_module._configure_sqlite_pragma(test_engine)
                db_module._engine = test_engine
                db_module._is_sqlite = True
                db_module._connected_db_name = str(temp_db_path)
                init_db()

                # 1. 로컬 디스크 영상 경로가 있는 스튜디오 완료건
                db_module.upsert_task(
                    task_id="t_disk",
                    filename="City Hunter/Angel Heart/ep22.avi",
                    status="COMPLETED",
                    stage="완료",
                    progress=100,
                    video_path=r"D:\애니메이션\City Hunter\Angel Heart\ep22.avi",
                    srt_path=r"D:\dev\sourceCode\transM\backend\data\processed\t_disk.srt",
                )
                db_module.add_completed_task(
                    "t_disk", "City Hunter/Angel Heart/ep22.avi", 10,
                    r"D:\dev\sourceCode\transM\backend\data\processed\t_disk.srt",
                    "/api/download/t_disk", "studio"
                )

                # 2. 브라우저 업로드 경로지만 filename에 하위 폴더가 있는 경우
                db_module.upsert_task(
                    task_id="t_rel",
                    filename="City Hunter/Movie.mkv",
                    status="COMPLETED",
                    stage="완료",
                    progress=100,
                    video_path=r"D:\dev\sourceCode\transM\backend\data\uploads\t_rel_Movie.mkv",
                    srt_path=r"D:\dev\sourceCode\transM\backend\data\processed\t_rel.srt",
                )
                db_module.add_completed_task(
                    "t_rel", "City Hunter/Movie.mkv", 20,
                    r"D:\dev\sourceCode\transM\backend\data\processed\t_rel.srt",
                    "/api/download/t_rel", "studio"
                )

                # 3. 디스크 자막 경로가 있는 경우
                db_module.add_completed_task(
                    "t_srt_disk", "Harry.Potter.mp4", 50,
                    r"D:\영화\해리포터\Harry.Potter.srt",
                    "/api/download/t_srt_disk", "studio"
                )

                # 4. 단일 업로드 파일 (폴더 정보 없음)
                db_module.upsert_task(
                    task_id="t_direct",
                    filename="single.mp4",
                    status="COMPLETED",
                    stage="완료",
                    progress=100,
                    video_path=r"D:\dev\sourceCode\transM\backend\data\uploads\t_direct_single.mp4",
                    srt_path=r"D:\dev\sourceCode\transM\backend\data\processed\t_direct.srt",
                )
                db_module.add_completed_task(
                    "t_direct", "single.mp4", 5,
                    r"D:\dev\sourceCode\transM\backend\data\processed\t_direct.srt",
                    "/api/download/t_direct", "studio"
                )

                rows = db_module.get_completed_tasks(limit=100)
                folder_by_id = {r["task_id"]: r["video_folder"] for r in rows}

                self.assertEqual(folder_by_id["t_disk"], r"D:\애니메이션\City Hunter\Angel Heart")
                self.assertEqual(folder_by_id["t_rel"], "City Hunter")
                self.assertEqual(folder_by_id["t_srt_disk"], r"D:\영화\해리포터")
                self.assertEqual(folder_by_id["t_direct"], "직접 업로드 (uploads)")

                test_engine.dispose()
            finally:
                db_module._engine = orig_engine
                db_module._is_sqlite = orig_is_sqlite
                db_module._connected_db_name = orig_db_name

        self.__class__.REPORT_ROWS.append({
            "case": "9. 작업완료건 영상 폴더별 조회(video_folder) 검증",
            "status": "PASS",
            "input": "디스크경로(D:\\애니메이션\\City Hunter\\Angel Heart), 상대경로(City Hunter/Movie.mkv), 디스크SRT(D:\\영화\\해리포터), 직접업로드(single.mp4)",
            "output": f"t_disk='{folder_by_id['t_disk']}', t_rel='{folder_by_id['t_rel']}', t_srt='{folder_by_id['t_srt_disk']}', t_direct='{folder_by_id['t_direct']}'",
            "detail": "completed_tasks + transm_tasks JOIN 기반 video_folder 자동 분류 및 Selectbox 그룹핑 데이터 검증 통과",
        })

    def test_10_deduplicate_completed_tasks_keeps_latest_only(self):
        """
        [Case 10] 작업완료건 중복 영상 과거 기록 삭제(최신건 유지) 검증:
        동일 영상에 대해 과거 완료건과 최신 완료건이 공존할 때 deduplicate_completed_tasks()와
        add_completed_task()가 과거 항목만 삭제하고 최신 1건만 남기며, sync_disk가 재삽입하지 않는지 검증.
        """
        from sqlalchemy import text

        orig_engine = db_module._engine
        orig_is_sqlite = db_module._is_sqlite
        orig_db_name = db_module._connected_db_name

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            temp_db_path = tmp_path / "qa_test_dedup.sqlite3"
            try:
                test_engine = create_engine(
                    f"sqlite:///{temp_db_path.as_posix()}",
                    connect_args={"check_same_thread": False, "timeout": 30.0},
                )
                db_module._configure_sqlite_pragma(test_engine)
                db_module._engine = test_engine
                db_module._is_sqlite = True
                db_module._connected_db_name = str(temp_db_path)
                init_db()

                with test_engine.begin() as conn:
                    conn.execute(text("""
                        INSERT INTO completed_tasks (task_id, filename, subtitle_count, srt_path, srt_download_url, task_type, completed_at)
                        VALUES
                          ('old_dup_1', 'XVSR-234.mp4', 100, 'D:\\disk\\XVSR-234.srt', '/api/download/old_dup_1', 'studio', '2026-11-13 10:00:00'),
                          ('new_keep_1', 'XVSR-234.mp4', 120, 'D:\\processed\\new_keep_1.srt', '/api/download/new_keep_1', 'studio', '2026-11-15 11:00:00'),
                          ('other_keep', 'MovieA.mp4', 80, 'D:\\processed\\other_keep.srt', '/api/download/other_keep', 'studio', '2026-11-14 09:00:00');
                    """))
                    conn.execute(text("""
                        INSERT INTO transm_tasks (task_id, filename, status, stage, progress, video_path)
                        VALUES
                          ('old_dup_1', 'XVSR-234.mp4', 'COMPLETED', '완료', 100, 'D:\\disk\\XVSR-234.mp4'),
                          ('new_keep_1', 'XVSR-234.mp4', 'COMPLETED', '완료', 100, 'D:\\disk\\XVSR-234.mp4'),
                          ('other_keep', 'MovieA.mp4', 'COMPLETED', '완료', 100, 'D:\\disk\\MovieA.mp4');
                    """))

                res = db_module.deduplicate_completed_tasks()
                self.assertEqual(res["removed_count"], 1)
                self.assertEqual(res["removed_task_ids"], ["old_dup_1"])
                self.assertEqual(res["remaining_count"], 2)

                remaining_ids = [r["task_id"] for r in db_module.get_completed_tasks(limit=100)]
                self.assertEqual(set(remaining_ids), {"new_keep_1", "other_keep"})

                # add_completed_task 호출 시 기존 MovieA.mp4 과거건 자동 대체 검증
                db_module.upsert_task("newer_movie_a", "MovieA.mp4", "COMPLETED", "완료", 100, video_path=r"D:\disk\MovieA.mp4")
                db_module.add_completed_task("newer_movie_a", "MovieA.mp4", 95, r"D:\processed\newer_movie_a.srt", "/api/download/newer_movie_a", "studio")
                final_ids = [r["task_id"] for r in db_module.get_completed_tasks(limit=100)]
                self.assertEqual(set(final_ids), {"new_keep_1", "newer_movie_a"})

                test_engine.dispose()
            finally:
                db_module._engine = orig_engine
                db_module._is_sqlite = orig_is_sqlite
                db_module._connected_db_name = orig_db_name

        self.__class__.REPORT_ROWS.append({
            "case": "10. 작업완료건 중복 영상 과거 기록 삭제 검증",
            "status": "PASS",
            "input": "XVSR-234.mp4(2026-11-13 vs 2026-11-15), MovieA.mp4(기존건 + 신규 재작업)",
            "output": f"일괄정리 삭제={res['removed_task_ids']} / 최종유지={sorted(final_ids)}",
            "detail": "중복 영상 과거건 일괄 삭제 및 신규 완료 시 기존 과거건 자동 대체 통과",
        })

    def test_11_active_llm_config_model_matches_provider(self):
        """
        [Case 11] 활성 LLM 설정의 'model' 키 정합성 검증:
        get_active_llm_config()가 현재 선택된 provider에 맞는 모델명을 'model' 키로 반환하여
        진행 단계 UI('현재 처리 단계')와 설정 모델명이 항상 일치하는지 검증.
        """
        from unittest.mock import patch
        import app.config as cfg_module

        cases = [
            ("ollama", {"llm_provider": "ollama", "ollama_model": "qwen2.5:14b"}, "qwen2.5:14b"),
            ("openai", {"llm_provider": "openai", "openai_model": "gpt-4o-mini"}, "gpt-4o-mini"),
            ("anthropic", {"llm_provider": "anthropic", "anthropic_model": "claude-3-5-haiku-latest"}, "claude-3-5-haiku-latest"),
            ("gemini", {"llm_provider": "gemini", "gemini_model": "gemini-2.5-pro"}, "gemini-2.5-pro"),
        ]
        results = {}
        for prov, fake_settings, expected_model in cases:
            with patch.object(cfg_module, "get_runtime_settings", return_value=fake_settings):
                active = cfg_module.get_active_llm_config()
                self.assertEqual(active["provider"], prov)
                self.assertEqual(active["model"], expected_model)
                results[prov] = active["model"]

        self.__class__.REPORT_ROWS.append({
            "case": "11. 활성 LLM 모델명('model' 키) 표시 일치 검증",
            "status": "PASS",
            "input": "ollama=qwen2.5:14b, openai=gpt-4o-mini, anthropic=claude-3-5-haiku-latest, gemini=gemini-2.5-pro",
            "output": ", ".join(f"{k}={v}" for k, v in results.items()),
            "detail": "get_active_llm_config()['model']이 선택된 provider별 설정 모델명을 정확히 반환함",
        })

    def test_12_vocal_separation_config_and_availability(self):
        """
        [Case 12] Demucs 보컬 분리 설정(vocal_separation_enabled/model) 및 가용성 검증:
        get_vocal_separation_config()와 is_vocal_separation_available()가 정상 동작하고
        설정 토글(True/False)이 반영되는지 검증.
        """
        from unittest.mock import patch
        import app.config as cfg_module
        from app.services.vocal_separator import is_vocal_separation_available

        avail = is_vocal_separation_available()
        self.assertTrue(avail, "Demucs vocal separation environment should be available")

        with patch.object(
            cfg_module,
            "get_runtime_settings",
            return_value={
                "vocal_separation_enabled": True,
                "vocal_separation_model": "htdemucs",
                "whisper_device": "cuda",
            },
        ):
            vcfg_on = cfg_module.get_vocal_separation_config()
            self.assertTrue(vcfg_on["enabled"])
            self.assertEqual(vcfg_on["model"], "htdemucs")
            self.assertTrue(vcfg_on["prefer_cuda"])

        with patch.object(
            cfg_module,
            "get_runtime_settings",
            return_value={
                "vocal_separation_enabled": False,
                "vocal_separation_model": "htdemucs",
                "whisper_device": "cpu",
            },
        ):
            vcfg_off = cfg_module.get_vocal_separation_config()
            self.assertFalse(vcfg_off["enabled"])
            self.assertFalse(vcfg_off["prefer_cuda"])

        self.__class__.REPORT_ROWS.append({
            "case": "12. Demucs 보컬 분리 전처리 설정 및 환경 가용성 검증",
            "status": "PASS",
            "input": "vocal_separation_enabled=True/False, model=htdemucs, device=cuda/cpu",
            "output": f"available={avail}, on={vcfg_on}, off={vcfg_off}",
            "detail": "Demucs(htdemucs) + torch + soundfile 가용성 및 설정 토글 정상 반영 통과",
        })

    def test_13_korean_stt_skips_llm_and_indistinct_speech_recovery(self):
        """
        [Case 13] 1차 추출 한국어 자막 LLM 정제 생략 및 부정확한 발음 자막 누락 방어 검증:
        1) 1차 STT 자막이 한국어일 때 refine_subtitles_with_llm()이 LLM 호출(0회) 없이 즉시 자막을 반환하는지 검증.
        2) _run_transcribe_pass()가 부정확한 발음 복원을 위한 완화 임계값(log_prob=-1.8, no_speech=0.90,
           min_speech_duration_ms=100, threshold=0.20)을 적용하고, 단어 타임스탬프 정렬이 일부 깨진 경우에도
           전체 문장(s.text)을 누락 없이 보존하는지 검증.
        """
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.services.llm_refiner import refine_subtitles_with_llm
        from app.services.whisper_stt import _run_transcribe_pass

        # 1. 한국어 1차 STT 자막 -> LLM 호출 0회 및 즉시 반환 검증
        ko_raw_segments = [
            {"index": 1, "start": 1.0, "end": 2.5, "raw_text": "오늘 날씨가 정말 좋네요.", "refined_text": "오늘 날씨가 정말 좋네요."},
            {"index": 2, "start": 3.0, "end": 4.8, "raw_text": "네, 산책하기 딱 좋은 날이에요.", "refined_text": "네, 산책하기 딱 좋은 날이에요."},
        ]
        llm_call_count = 0

        def forbidden_chat_completion(*args, **kwargs):
            nonlocal llm_call_count
            llm_call_count += 1
            raise AssertionError("한국어 1차 자막은 LLM을 호출하면 안 됩니다!")

        progress_steps = []
        with patch("app.services.llm_refiner.chat_completion", side_effect=forbidden_chat_completion), \
             patch("app.services.llm_refiner.get_all_dictionary_map", return_value={}):
            out_ko = refine_subtitles_with_llm(
                ko_raw_segments,
                progress_callback=lambda c, t: progress_steps.append((c, t)),
            )

        self.assertEqual(llm_call_count, 0)
        self.assertEqual(out_ko[0]["refined_text"], "오늘 날씨가 정말 좋네요.")
        self.assertEqual(out_ko[1]["refined_text"], "네, 산책하기 딱 좋은 날이에요.")
        self.assertEqual(progress_steps, [(1, 1)])

        # 2. 부정확한 발음 임계값 및 words 정렬 유실 시 세그먼트 전체 텍스트 보존 검증
        captured_kwargs = {}

        class DummyModel:
            def transcribe(self, audio_path, **kwargs):
                captured_kwargs.update(kwargs)
                # words 정렬이 어눌한 발음 때문에 '어...' 2글자만 잡히고 실제 s.text는 15글자인 케이스 시뮬레이션
                seg1 = SimpleNamespace(
                    start=1.0,
                    end=3.2,
                    text="어... 그러니까 내가 하고 싶은 말은",
                    words=[SimpleNamespace(start=1.0, end=1.3, word="어...")],
                )
                info = SimpleNamespace(language="ko", language_probability=0.95, duration=5.0)
                return [seg1], info

        recovered_segs = _run_transcribe_pass(DummyModel(), Path("dummy.wav"))
        self.assertEqual(captured_kwargs.get("no_speech_threshold"), 0.90)
        self.assertEqual(
            captured_kwargs.get("log_prob_threshold") or captured_kwargs.get("logprob_threshold"),
            -1.8,
        )
        self.assertEqual(captured_kwargs["vad_parameters"]["threshold"], 0.20)
        self.assertEqual(captured_kwargs["vad_parameters"]["min_speech_duration_ms"], 100)
        self.assertEqual(len(recovered_segs), 1)
        self.assertEqual(recovered_segs[0]["raw_text"], "어... 그러니까 내가 하고 싶은 말은")

        self.__class__.REPORT_ROWS.append({
            "case": "13. 한국어 1차 자막 LLM 생략 및 부정확한 발음 누락 방어 검증",
            "status": "PASS",
            "input": "한국어 STT 2건 + 어눌한 발음(words 정렬 부분 유실 '어...' vs 전체 문장 '어... 그러니까 내가 하고 싶은 말은')",
            "output": f"LLM호출={llm_call_count}회, 복원문장='{recovered_segs[0]['raw_text']}', log_prob={captured_kwargs.get('log_prob_threshold')}",
            "detail": "한국어 1차 추출 시 LLM 정제 즉시 생략(0회 호출) 및 부정확 발음 세그먼트 누락 방어 통과",
        })

    def test_14_retry_failed_studio_queue_items(self):
        """
        [Case 14] 오류 발생 항목(FAILED) 개별 및 전체 재작업(WAITING 전환) 검증:
        retry_failed_studio_queue_items()가 특정 queue_ids 지정 시 해당 항목만, 미지정 시 전체 FAILED 항목을
        WAITING 상태(task_id=NULL, error=NULL)로 초기화하고 transm_tasks의 FAILED 레코드를 정리하는지 검증.
        """
        orig_engine = db_module._engine
        orig_is_sqlite = db_module._is_sqlite
        orig_db_name = db_module._connected_db_name

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            temp_db_path = tmp_path / "qa_test_retry_failed.sqlite3"
            try:
                test_engine = create_engine(
                    f"sqlite:///{temp_db_path.as_posix()}",
                    connect_args={"check_same_thread": False, "timeout": 30.0},
                )
                db_module._configure_sqlite_pragma(test_engine)
                db_module._engine = test_engine
                db_module._is_sqlite = True
                db_module._connected_db_name = str(temp_db_path)
                init_db()

                db_module.upsert_task("t_fail_1", "ep01.mp4", "FAILED", "오류", 30, error="FFmpeg error")
                db_module.upsert_task("t_fail_2", "ep02.mp4", "FAILED", "오류", 45, error="LLM timeout")
                db_module.upsert_studio_queue_items([
                    {"id": "q_fail_1", "filename": "ep01.mp4", "size": 1000, "status": "FAILED", "task_id": "t_fail_1", "error": "FFmpeg error"},
                    {"id": "q_fail_2", "filename": "ep02.mp4", "size": 2000, "status": "FAILED", "task_id": "t_fail_2", "error": "LLM timeout"},
                    {"id": "q_wait_3", "filename": "ep03.mp4", "size": 3000, "status": "WAITING", "task_id": None, "error": None},
                ])

                # 1. 단건 재작업 (q_fail_1)
                res_single = db_module.retry_failed_studio_queue_items(["q_fail_1"])
                self.assertEqual(res_single["retried_count"], 1)
                self.assertEqual(res_single["retried_ids"], ["q_fail_1"])
                self.assertEqual(res_single["old_task_ids"], ["t_fail_1"])
                self.assertIsNone(db_module.get_task("t_fail_1"))
                self.assertIsNotNone(db_module.get_task("t_fail_2"))

                q_after_single = {it["id"]: it for it in db_module.get_studio_queue()}
                self.assertEqual(q_after_single["q_fail_1"]["status"], "WAITING")
                self.assertIsNone(q_after_single["q_fail_1"]["task_id"])
                self.assertIsNone(q_after_single["q_fail_1"]["error"])
                self.assertEqual(q_after_single["q_fail_2"]["status"], "FAILED")

                # 2. 남은 전체 오류건 재작업 (queue_ids=None)
                res_all = db_module.retry_failed_studio_queue_items(None)
                self.assertEqual(res_all["retried_count"], 1)
                self.assertEqual(res_all["retried_ids"], ["q_fail_2"])
                self.assertIsNone(db_module.get_task("t_fail_2"))

                q_after_all = {it["id"]: it for it in db_module.get_studio_queue()}
                self.assertEqual(q_after_all["q_fail_2"]["status"], "WAITING")
                self.assertIsNone(q_after_all["q_fail_2"]["task_id"])
                self.assertIsNone(q_after_all["q_fail_2"]["error"])

                test_engine.dispose()
            finally:
                db_module._engine = orig_engine
                db_module._is_sqlite = orig_is_sqlite
                db_module._connected_db_name = orig_db_name

        self.__class__.REPORT_ROWS.append({
            "case": "14. 오류 발생 항목(FAILED) 개별·전체 재작업 검증",
            "status": "PASS",
            "input": "q_fail_1(FAILED), q_fail_2(FAILED), q_wait_3(WAITING)",
            "output": f"단건재작업={res_single['retried_ids']}, 전체재작업={res_all['retried_ids']} -> 전원 WAITING 전환",
            "detail": "개별 및 전체 오류건 WAITING 초기화(task_id/error 해제) 및 실패 태스크 정리 통과",
        })

    def test_15_ollama_token_repeat_limit_adaptive_retry(self):
        """
        [Case 15] Ollama 'prediction aborted, token repeat limit reached' 발생 시 적응형 재시도 검증:
        1차 호출에서 token repeat limit(500) 예외가 발생했을 때, 2차 재시도에서 temperature와
        repeat_penalty, repeat_last_n을 상향하고 format='json' 제약을 해제하여 루프를 즉시 탈출하는지 검증.
        """
        from unittest.mock import patch
        import copy
        from app.services.llm_provider import chat_completion

        call_snapshots = []

        class FakeOllamaClient:
            def __init__(self, *args, **kwargs):
                pass

            def chat(self, **kwargs):
                call_snapshots.append(copy.deepcopy(kwargs))
                if len(call_snapshots) == 1:
                    raise RuntimeError("prediction aborted, token repeat limit reached (status code: 500)")
                return {"message": {"content": '{"subtitles": [{"id": 1, "text": "반복 루프 탈출 성공"}]}'}}

        with patch("app.services.llm_provider.ollama.Client", FakeOllamaClient), \
             patch("app.services.llm_provider.get_runtime_settings", return_value={"llm_provider": "ollama", "ollama_model": "qwen2.5:14b"}):
            reply = chat_completion(
                messages=[{"role": "user", "content": "test"}],
                temperature=0.2,
                format_json=True,
                max_retries=3,
            )

        self.assertEqual(len(call_snapshots), 2)
        first_call, second_call = call_snapshots[0], call_snapshots[1]
        self.assertEqual(first_call.get("format"), "json")
        self.assertAlmostEqual(first_call["options"]["temperature"], 0.2)
        self.assertEqual(first_call["options"]["repeat_last_n"], 128)

        # 2차 재시도에서는 format='json'이 해제되고 temperature/repeat_penalty/repeat_last_n이 상향되어야 함
        self.assertNotIn("format", second_call)
        self.assertGreater(second_call["options"]["temperature"], 0.2)
        self.assertGreater(second_call["options"]["repeat_penalty"], first_call["options"]["repeat_penalty"])
        self.assertEqual(second_call["options"]["repeat_last_n"], 256)
        self.assertIn("seed", second_call["options"])
        self.assertIn("반복 루프 탈출 성공", reply)

        self.__class__.REPORT_ROWS.append({
            "case": "15. Ollama 토큰 반복 한도(token repeat limit) 적응형 재시도 검증",
            "status": "PASS",
            "input": "1차: temp=0.2, format='json' -> 'prediction aborted, token repeat limit reached (500)'",
            "output": f"2차 재시도: temp={second_call['options']['temperature']}, penalty={second_call['options']['repeat_penalty']}, format={second_call.get('format')} -> 즉시 성공",
            "detail": "동일 파라미터 반복 실패 없이 샘플링 온도·페널티 상향 및 JSON 문법 강제 해제로 재시도 1회 만에 복구 통과",
        })

    def test_16_no_ellipsis_on_valid_whisper_segments(self):
        """
        [Case 16] Whisper 추출 자막(raw_text)이 존재할 때 '...' 오번역 방지 및 정상 번역 복구 검증:
        1) 영문 약어+조사('CIA가', 'DNA는', 'DJ는', 'VIP들을'), 반복 감탄사('Hey! Hey!'), 일반 단문('Maybe.', 'What is that?')이
           '...'으로 탈락하지 않고 정상 한국어로 번역·통과되는지 검증.
        2) LLM이 중첩 JSON({'subtitles': [{'id': 1, 'text': '...'}]})으로 응답하거나 JSON 실패 시 평문 번역 폴백으로
           단 1건도 '...'이 나오지 않는지 검증.
        3) filter_clean_checkpoint가 기존 체크포인트의 '...' 항목을 자동 제거하여 재번역 대상으로 복구하는지 검증.
        """
        from unittest.mock import patch
        from app.services.llm_refiner import (
            sanitize_subtitle_text,
            is_valid_korean_result,
            fast_translate_short,
            refine_single_segment_fallback,
            filter_clean_checkpoint,
        )

        # 1. 영문 약어+한국어 조사 조합이 RE_MIXED_GIBBERISH에 걸려 '...'으로 삭제되지 않는지 검증
        acronym_cases = [
            ("CIA just got a hit on the boy.", "CIA가 막 그 소년을 찾아냈어."),
            ("The DNA belongs to Judge Cirillo.", "그 DNA는 서릴로 판사의 것이야."),
            ("You know, Becca, DJing is not a profession.", "있잖아 베카, DJ는 직업이 아니야."),
            ("If I didn't work with cops at IA...", "내가 IA에서 경찰들과 일하지 않았다면..."),
        ]
        for raw_en, ko_trans in acronym_cases:
            san = sanitize_subtitle_text(raw_en, ko_trans)
            self.assertEqual(san, ko_trans)
            self.assertTrue(is_valid_korean_result(raw_en, san))

        # 2. 반복 감탄사 및 단문 즉시 번역 검증
        self.assertEqual(fast_translate_short("Hey! Hey!"), "이봐! 이봐!")
        self.assertEqual(fast_translate_short("Hello? Hello?"), "여보세요? 여보세요?")
        self.assertEqual(fast_translate_short("Maybe."), "아마도")
        self.assertEqual(fast_translate_short("What is that?"), "저게 뭐야?")
        self.assertEqual(fast_translate_short("You guys okay?"), "너희들 괜찮아?")

        # 3. 단건 폴백에서 중첩 JSON({'subtitles': [...]}) 응답 및 평문 번역 폴백 검증
        with patch(
            "app.services.llm_refiner.chat_completion",
            return_value='{"subtitles": [{"id": 1323, "text": "그 자식 오라고 해."}]}',
        ):
            res_nested = refine_single_segment_fallback(None, 1323, "Let the bastard come.", {}, "영어")
        self.assertEqual(res_nested, "그 자식 오라고 해.")

        # 4. 체크포인트 내 '...' 항목 자동 퍼지(재번역 대상 복구) 검증
        segs_by_id = {
            1: {"index": 1, "raw_text": "Come on, you want me to cut my hand off or what?"},
            2: {"index": 2, "raw_text": "정상 번역된 원문"},
        }
        dirty_cp = {1: "...", 2: "정상 번역된 자막입니다."}
        cleaned_cp = filter_clean_checkpoint(dirty_cp, segs_by_id, {})
        self.assertNotIn(1, cleaned_cp)
        self.assertEqual(cleaned_cp.get(2), "정상 번역된 자막입니다.")

        self.__class__.REPORT_ROWS.append({
            "case": "16. Whisper 추출 자막의 '...' 누락 방지 및 정상 번역 복구 검증",
            "status": "PASS",
            "input": "약어+조사('CIA가', 'DNA는'), 반복어('Hey! Hey!'), 중첩JSON 응답, 체크포인트 '...'",
            "output": f"CIA/DNA 통과, 'Hey! Hey!'->'{fast_translate_short('Hey! Hey!')}', #1323->'{res_nested}', '...' 체크포인트 퍼지 완료",
            "detail": "원문 존재 시 '...' 탈락 원천 차단 및 기존 '...' 체크포인트/자막 자동 재번역 복구 통과",
        })

    def test_17_korean_stt_intro_foreign_noise_filter_and_natural_jp_colloquial(self):
        """
        [Case 17] 한국어 영상 초반 일본어 STT 환각 제거 및 일본어 자연스러운 구어체 번역 검증:
        1) 한국어 자막 초반에 섞인 일본어 노이즈 세그먼트(#1~#3)가 자동 제거되고 정상 한국어 자막만 남는지 검증.
        2) 'もしもーし。'가 '모시모시'로 음차되지 않고 '여보세요?'로 번역되며, '気に入らねえんだよ'가 '마음에 안 든다고'로 번역되는지 검증.
        """
        from unittest.mock import patch
        from app.services.llm_refiner import (
            refine_subtitles_with_llm,
            fast_translate_short,
            transliterate_kana_to_hangul,
        )

        # 1. 한국어 영상 초반 일본어 STT 노이즈 3건 + 한국어 본편 대사
        mixed_ko_segments = [
            {"index": 1, "start": 177.42, "end": 178.0, "raw_text": "やばん、あ provincial なんげ?", "refined_text": "やばん、あ provincial なんげ?"},
            {"index": 2, "start": 181.76, "end": 182.44, "raw_text": "白とペイクト悪したら", "refined_text": "白とペイクト悪したら"},
            {"index": 3, "start": 257.96, "end": 258.3, "raw_text": "したら 煽き、打ち上げてしまった", "refined_text": "したら 煽き、打ち上げてしまった"},
            {"index": 4, "start": 259.85, "end": 261.05, "raw_text": "응", "refined_text": "응"},
            {"index": 5, "start": 286.6, "end": 288.06, "raw_text": "여기서도 해야 돼?", "refined_text": "여기서도 해야 돼?"},
            {"index": 6, "start": 329.69, "end": 331.27, "raw_text": "몇 살인지 알아야지", "refined_text": "몇 살인지 알아야지"},
            {"index": 7, "start": 333.81, "end": 334.77, "raw_text": "몇 살이야?", "refined_text": "몇 살이야?"},
            {"index": 8, "start": 335.45, "end": 336.45, "raw_text": "스물네 살", "refined_text": "스물네 살"},
        ]
        with patch("app.services.llm_refiner.get_all_dictionary_map", return_value={}):
            cleaned_ko = refine_subtitles_with_llm(mixed_ko_segments)

        self.assertEqual(len(cleaned_ko), 5)
        self.assertEqual([s["refined_text"] for s in cleaned_ko], [
            "응", "여기서도 해야 돼?", "몇 살인지 알아야지", "몇 살이야?", "스물네 살"
        ])
        self.assertEqual([s["index"] for s in cleaned_ko], [1, 2, 3, 4, 5])

        # 2. 일본어 구어체 표현 및 장음('もしもーし。') 자연 번역 vs 일반 히라가나 음차 차단 검증
        self.assertEqual(fast_translate_short("もしもーし。"), "여보세요~")
        self.assertEqual(fast_translate_short("気に入らねえんだよ"), "마음에 안 든다고")
        self.assertIsNone(transliterate_kana_to_hangul("もしもーし"))
        self.assertEqual(transliterate_kana_to_hangul("ユメちゃん"), "유메짱")

        self.__class__.REPORT_ROWS.append({
            "case": "17. 한국어 영상 초반 일본어 노이즈 제거 및 일본어 구어체 번역 검증",
            "status": "PASS",
            "input": "초반 일본어 노이즈 3건 + 한국어 5건 / 'もしもーし。', '気に入らねえんだよ'",
            "output": f"노이즈제거후={len(cleaned_ko)}건(첫대사='{cleaned_ko[0]['refined_text']}'), 'もしもーし。'->'{fast_translate_short('もしもーし。')}'",
            "detail": "한국어 영상 내 외국어 STT 환각 완벽 제거 및 일본어 구어체 자연 의역('모시모시' 음차 방지) 통과",
        })


def run_and_print_report() -> int:
    suite = unittest.TestLoader().loadTestsFromTestCase(QAPipelineTestSuite)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    print("\n" + "=" * 110)
    print(" [TransM QA 파이프라인 자동화 단위 테스트 리포트]")
    print("=" * 110)
    for row in QAPipelineTestSuite.REPORT_ROWS:
        print(f"- [{row['status']}] {row['case']}")
        print(f"  * 입력: {row['input']}")
        print(f"  * 출력: {row['output']}")
        print(f"  * 검증: {row['detail']}")
    print("=" * 110)
    print(f"총 실행: {result.testsRun}건 | 성공: {result.testsRun - len(result.failures) - len(result.errors)}건 | 실패: {len(result.failures) + len(result.errors)}건")
    print("=" * 110)

    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(run_and_print_report())
