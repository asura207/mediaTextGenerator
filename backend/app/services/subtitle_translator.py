import json
import logging
import re
import time
from pathlib import Path
from typing import List, Dict, Any, Optional, Callable

from app.config import (
    OLLAMA_HOST,
    get_llm_batch_size,
    get_active_llm_provider,
    get_runtime_settings,
)
from app.database import get_all_dictionary_map
from app.services.language_detector import LANG_NAMES, detect_subtitles_language
from app.services.llm_provider import chat_completion
from app.services.llm_refiner import (
    clean_json_response,
    extract_translations_from_parsed,
    extract_subtitles_via_regex,
    fast_translate_short,
    transliterate_kana_to_hangul,
    sanitize_subtitle_text,
    is_valid_korean_result,
    is_foreign_text as refiner_is_foreign_text,
    _match_proper_noun_in_text,
    _extract_single_json_text,
    _direct_plain_korean_translate,
    _pivot_translate_via_english,
    _has_any_unicode_letter,
    is_ellipsis_only,
    apply_dictionary_postprocess as refiner_apply_dictionary_postprocess,
)

logger = logging.getLogger(__name__)

RE_CHINESE = re.compile(r'[\u4e00-\u9fff]')
RE_JAPANESE = re.compile(r'[\u3040-\u30ff\uff65-\uff9f]')
RE_KOREAN = re.compile(r'[\uac00-\ud7af\u3131-\u318e]')

TARGET_LANG_NAMES = {k: v for k, v in LANG_NAMES.items() if k != "unknown"}

# 20년 차 시니어 번역가 페르소나 기본 템플릿 ({0}: 원본 언어, {1}: 대상 언어)
SENIOR_TRANSLATOR_PROMPT_TEMPLATE = """당신은 20년 차 이상의 경력을 가진 베테랑 다국어(영어·일본어·중국어·유럽어 등 모든 외국어) 전문 시니어 영상 번역가입니다.
다음 자막을 {0}에서 실제 현지인이 일상에서 대화하듯 자연스럽고 매끄러운 구어체 {1}(으)로 번역해 주세요.
단어를 1:1로 바꾼 기계적 직역투('~하는 것이다', '~되어진다', '무엇이 당신을 데려왔나요', '안 좋아하는 거야', '결전 카드' 등)를 절대 피하고, 장면의 맥락·감정선·캐릭터의 성격과 말투(반말/존댓말 일관성)를 살려 자연스러운 일상 구어체 대사로 의역해 주세요.
번역 전반에 걸쳐 캐릭터 이름, 용어, 호칭의 일관성을 유지해 주세요.
자막의 줄 순서, 줄바꿈, 서식 태그, 특수 기호는 제공된 그대로 정확하게 유지해 주세요.
설명을 덧붙이거나, 대사를 생략하거나, 분리된 자막을 하나로 합치지 마세요.

[추가 필수 준수 규칙]
1. 인명 음차 및 한자 오독 금지: 캐릭터 이름(예: Harry->해리, Becca->베카, 春菜->하루나, 遥香->하루카, 冴羽->사에바)은 뜻을 번역하거나 중국어식 한자음으로 읽지 말고 원어 발음대로 표기하세요(고유명사 사전 등록 단어는 사전 표기 최우선).
2. 고유명사 사전 최우선 적용: 함께 제공되는 [고유명사 사전]에 등록된 원문 단어가 대사에 등장할 경우, 반드시 사전에 지정된 '번역 단어'를 그대로 사용해 주세요.
3. 모든 외국어 관용구·구어 표현의 자연스러운 의역:
   - 영어 예: "What brings you here?"->"여긴 어쩐 일이야?", "It doesn't make any sense."->"말도 안 되는 소리야.", "Don't get me wrong."->"오해하지 마.", "I got your back."->"내가 뒤를 봐줄게."
   - 중국어 예: "你算什么东西？"->"네까짓 게 뭔데?", "怎么回事？"->"어떻게 된 일이야?", "别往心里去"->"마음에 담아두지 마"
   - 일본어 예: "気に入らねえんだよ"->"마음에 안 든다고", "切り札"->"비장의 카드", "借りを作る"->"신세를 지다", "もしもーし"->"여보세요~", "おっぱい"->"가슴"
4. 화자 말투(반말/존댓말) 일관성 및 대명사 정리: 불필요한 번역투 대명사('당신은', '그녀는', '그것은')를 생략하고 앞뒤 맥락에 맞게 반말/존댓말을 일관되게 유지하세요.
5. 감탄사, 비명, 신음, 숨소리 100% 보존: 등장인물의 감탄사, 비명, 신음, 호흡(예: '앗!', '아아...', '으윽!', '음...', '꺄악!', '하아...')은 삭제하지 말고 1:1로 온전히 살려두세요.
6. 대상 언어 전용 출력(다른 언어 문자 혼입 금지): 대상 언어가 한국어({1})인 경우 중국어(한자/간체자/번체자)나 일본어(가나), 영어 알파벳을 출력에 절대 남기지 말고 오직 순수 한국어 한글로만 작성하세요.
{dictionary_section}
[출력 형식]
반드시 아래 JSON 형식으로만 응답하세요:
{{
  "subtitles": [
    {{"id": 1, "text": "{1} 구어체 번역 문장"}}
  ]
}}"""


def detect_source_language_name(segments: List[Dict[str, Any]]) -> str:
    """Detects source language across all world languages for dynamic prompt substitution."""
    try:
        info = detect_subtitles_language(segments)
        code = info.get("code", "unknown")
        name = info.get("name", "")
        if code != "unknown" and name:
            return name.split(" (")[0].strip() or code
    except Exception:
        pass
    return "원문 언어"


def build_dictionary_prompt_section(batch_segments: List[Dict[str, Any]], dict_map: Dict[str, str]) -> str:
    """Builds a formatted [고유명사 사전] section if any registered source words appear in the batch (word-boundary aware)."""
    if not dict_map:
        return ""
    matched: Dict[str, str] = {}
    sorted_items = sorted(dict_map.items(), key=lambda kv: len(kv[0] or ""), reverse=True)
    for s in batch_segments:
        txt = str(s.get("refined_text") or s.get("text") or s.get("raw_text") or "")
        for src, tgt in sorted_items:
            if src and tgt and _match_proper_noun_in_text(src, txt):
                matched[src] = tgt
    if not matched:
        return ""

    lines = ["\n[고유명사 사전 (원문 단어 -> 지정 번역 단어)]"]
    for src, tgt in matched.items():
        lines.append(f"- {src} -> {tgt}")
    return "\n".join(lines)


def apply_dictionary_postprocess(orig_text: str, trans_text: str, dict_map: Dict[str, str]) -> str:
    """
    Ensures that proper nouns registered in the dictionary are accurately reflected
    in the translated subtitle using boundary-aware matching and Korean particle harmonization.
    """
    return refiner_apply_dictionary_postprocess(orig_text, trans_text, dict_map)


def is_foreign_text(text: str) -> bool:
    """Checks if text contains any non-Korean foreign script or untranslated Latin words."""
    return refiner_is_foreign_text(text)


def is_valid_translation_result(original: str, result: str, target_lang: str, dict_map: Optional[Dict[str, str]] = None) -> bool:
    """Validates that translation actually produced clean text in target language."""
    if not result or not str(result).strip():
        return False
    res_str = str(result).strip()
    if target_lang == "ko":
        return is_valid_korean_result(original, res_str, dict_map)
    return True


def translate_single_segment_fallback(
    seg_id: int,
    original_text: str,
    target_lang: str,
    target_lang_name: str,
    source_lang_name: str = "원문 언어",
    dict_map: Optional[Dict[str, str]] = None,
    prior_bad_output: str = "",
    context_hint: str = "",
) -> str:
    """Single segment translation fallback with Senior Translator persona, surrounding dialogue context, dictionary lookup, and multi-turn self-correction."""
    if not original_text or not str(original_text).strip():
        return "..."
    orig_clean = str(original_text).strip()
    if target_lang == "ko":
        fast_hit = fast_translate_short(orig_clean)
        if fast_hit:
            if dict_map:
                fast_hit = apply_dictionary_postprocess(orig_clean, fast_hit, dict_map)
            return fast_hit

    dict_map = dict_map or {}
    dict_section = build_dictionary_prompt_section([{"text": orig_clean}], dict_map)
    ctx_block = f"\n[주변 대사 맥락 (말투·상황 참고용)]\n{context_hint}" if context_hint else ""

    extra_ko_rule = (
        "기계적 직역투('~하는 것이다', '당신의 ~')를 피하고 실제 한국인이 일상에서 대화하듯 자연스러운 구어체로 의역하세요. "
        "중국어(한자/간체자/번체자)나 일본어(히라가나/가타카나), 영어 알파벳을 출력에 절대 남기지 말고 오직 순수 한국어 한글(가-힣)로만 작성하세요. "
        if target_lang == "ko"
        else ""
    )
    system_prompt = (
        f"당신은 20년 차 이상의 경력을 가진 베테랑 다국어 전문 시니어 영상 번역가입니다. "
        f"입력된 자막 한 줄을 {source_lang_name}에서 자연스러운 일상 구어체 {target_lang_name}로 번역하여 "
        '반드시 {"text": "번역된 자막"} 형식의 JSON으로만 응답하세요. '
        f"{extra_ko_rule}"
        "인명과 고유명사는 뜻을 번역하지 말고 대상 언어 발음 표기를 유지하세요. "
        f"{dict_section}{ctx_block}\n"
        "절대로 설명이나 부연 해설을 덧붙이지 마세요."
    )
    user_prompt = json.dumps({"id": seg_id, "text": orig_clean}, ensure_ascii=False)

    last_bad = str(prior_bad_output or "").strip()
    temperatures = (0.15, 0.25, 0.35)
    for attempt in range(3):
        try:
            messages: List[Dict[str, str]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if last_bad:
                messages.append(
                    {"role": "assistant", "content": json.dumps({"text": last_bad}, ensure_ascii=False)}
                )
                messages.append({
                    "role": "user",
                    "content": (
                        f"오류: 직전 응답 '{last_bad[:80]}'이(가) {target_lang_name} 번역 기준에 맞지 않거나 원문/외국어가 남아 있습니다. "
                        f"반드시 100% {target_lang_name}로만 다시 번역해 "
                        '{"text": "번역된 자막"} JSON으로 응답하세요.'
                    ),
                })

            content = chat_completion(
                messages=messages,
                temperature=temperatures[attempt],
                format_json=True,
                max_tokens=256,
                timeout=45.0,
            )
            raw_candidate = _extract_single_json_text(content)
            candidate = sanitize_subtitle_text(orig_clean, raw_candidate) if target_lang == "ko" else raw_candidate
            if dict_map:
                candidate = apply_dictionary_postprocess(orig_clean, candidate, dict_map)

            if candidate and is_valid_translation_result(orig_clean, candidate, target_lang, dict_map):
                return candidate
            if raw_candidate:
                last_bad = raw_candidate
        except Exception as e:
            logger.warning(f"Single segment translation fallback failed for #{seg_id} (attempt {attempt + 1}): {e}")

    if target_lang == "ko":
        plain_ko = _direct_plain_korean_translate(orig_clean, dict_map, context_hint=context_hint)
        if plain_ko and not is_ellipsis_only(plain_ko):
            return plain_ko
        fb = fast_translate_short(orig_clean) or transliterate_kana_to_hangul(orig_clean)
        if fb and (not is_ellipsis_only(fb) or not _has_any_unicode_letter(orig_clean)):
            if dict_map:
                fb = apply_dictionary_postprocess(orig_clean, fb, dict_map)
            return fb
        pivot = _pivot_translate_via_english(orig_clean)
        if pivot and not is_ellipsis_only(pivot):
            if dict_map:
                pivot = apply_dictionary_postprocess(orig_clean, pivot, dict_map)
            return pivot
        return "..." if not _has_any_unicode_letter(orig_clean) else (fb or orig_clean)
    return "..."


def translate_batch(
    batch_segments: List[Dict[str, Any]],
    target_lang: str,
    target_lang_name: str,
    source_lang_name: str,
    dict_map: Dict[str, str],
    prev_context: Optional[List[Dict[str, Any]]] = None,
) -> Dict[int, str]:
    """Translates a batch of subtitle segments using the Senior Translator persona, dialogue context, & dictionary injection."""
    input_payload = [
        {"id": s.get("index") or s.get("id"), "text": s.get("refined_text") or s.get("text") or s.get("raw_text") or ""}
        for s in batch_segments
    ]

    context_section = ""
    if prev_context:
        ctx_lines = [
            f"- [{c.get('index') or c.get('id')}] 원문: {c.get('original_text') or c.get('raw_text') or ''} -> 번역: {c.get('refined_text') or c.get('text') or ''}"
            for c in prev_context[-3:]
            if (c.get("refined_text") or c.get("text"))
        ]
        if ctx_lines:
            context_section = (
                "\n[직전 대사 맥락 (화자 말투·반말/존댓말 일관성 참고용 — 출력 JSON에는 절대 포함하지 마세요)]\n"
                + "\n".join(ctx_lines)
                + "\n"
            )

    dict_section = build_dictionary_prompt_section(batch_segments, dict_map)
    system_prompt = SENIOR_TRANSLATOR_PROMPT_TEMPLATE.format(
        source_lang_name,
        target_lang_name,
        dictionary_section=dict_section
    )
    user_prompt = (
        f"{context_section}"
        f"다음 자막 세그먼트들을 기계적 직역 없이 앞뒤 대사 흐름과 말투가 자연스럽게 이어지는 일상 구어체 {target_lang_name}로 번역해 주세요:\n"
        f"{json.dumps(input_payload, ensure_ascii=False)}"
    )

    try:
        response_text = chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            temperature=0.25,
            format_json=True,
            max_tokens=1800,
            timeout=75.0
        )
    except Exception as e:
        logger.warning(f"Batch chat completion failed: {e}. Falling back to single-segment processing.")
        response_text = ""

    result_map = {}
    if response_text:
        cleaned_json = clean_json_response(response_text)
        if not cleaned_json:
            result_map = extract_subtitles_via_regex(response_text)
        else:
            try:
                parsed = json.loads(cleaned_json)
                result_map = extract_translations_from_parsed(parsed)
            except Exception as e:
                logger.warning(f"Could not parse translation batch JSON ({e}). Falling back to regex.")
                result_map = extract_subtitles_via_regex(response_text)

    # Validation and post-processing pass
    for idx_in_b, seg in enumerate(batch_segments):
        sid = seg.get("index") or seg.get("id")
        orig = seg.get("refined_text") or seg.get("text") or seg.get("raw_text") or ""
        raw_cand = result_map.get(sid, "")
        neighbor_lines = []
        if idx_in_b > 0:
            prev_s = batch_segments[idx_in_b - 1]
            prev_sid = prev_s.get("index") or prev_s.get("id")
            prev_orig = prev_s.get("refined_text") or prev_s.get("text") or prev_s.get("raw_text") or ""
            prev_tr = result_map.get(prev_sid, "")
            neighbor_lines.append(f"이전 대사: {prev_orig}" + (f" -> {prev_tr}" if prev_tr else ""))
        if idx_in_b + 1 < len(batch_segments):
            next_s = batch_segments[idx_in_b + 1]
            next_orig = next_s.get("refined_text") or next_s.get("text") or next_s.get("raw_text") or ""
            neighbor_lines.append(f"다음 대사: {next_orig}")
        local_ctx = "\n".join(neighbor_lines)

        if raw_cand:
            candidate = raw_cand
            if target_lang == "ko":
                candidate = sanitize_subtitle_text(orig, candidate)
            # Apply Proper Noun Dictionary replacement
            candidate = apply_dictionary_postprocess(orig, candidate, dict_map)
            if is_valid_translation_result(orig, candidate, target_lang, dict_map):
                result_map[sid] = candidate
            else:
                logger.debug(f"Segment #{sid} translation batch output rejected ('{raw_cand}'). Retrying individually.")
                recovered = translate_single_segment_fallback(
                    sid, orig, target_lang, target_lang_name, source_lang_name, dict_map,
                    prior_bad_output=raw_cand, context_hint=local_ctx
                )
                result_map[sid] = recovered
                if not is_valid_translation_result(orig, recovered, target_lang, dict_map):
                    logger.warning(f"Segment #{sid} could not be cleanly translated to {target_lang_name} ('{orig}') -> '{recovered}'")
        else:
            result_map[sid] = translate_single_segment_fallback(
                sid, orig, target_lang, target_lang_name, source_lang_name, dict_map, context_hint=local_ctx
            )

    return result_map


def filter_clean_trans_checkpoint(
    checkpoint: Dict[int, str],
    segments_by_id: Dict[int, Dict[str, Any]],
    target_lang: str,
    dict_map: Dict[str, str]
) -> Dict[int, str]:
    """Sanitizes cached checkpoint items and applies dictionary postprocessing."""
    clean: Dict[int, str] = {}
    for sid, val in checkpoint.items():
        orig_seg = segments_by_id.get(sid)
        orig_text = (orig_seg.get("refined_text") or orig_seg.get("text") or orig_seg.get("raw_text") or "") if orig_seg else ""
        sanitized = sanitize_subtitle_text(orig_text, val) if target_lang == "ko" else val
        sanitized = apply_dictionary_postprocess(orig_text, sanitized, dict_map)
        if is_valid_translation_result(orig_text, sanitized, target_lang, dict_map):
            clean[sid] = sanitized
        else:
            logger.info(f"Purging invalid/untranslated translation checkpoint #{sid}: '{val}'")
    return clean


def translate_subtitles_list(
    segments: List[Dict[str, Any]],
    target_lang: str = "ko",
    batch_size: Optional[int] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    checkpoint_callback: Optional[Callable[[Dict[int, str]], None]] = None,
    initial_checkpoint: Optional[Dict[int, str]] = None
) -> List[Dict[str, Any]]:
    """
    Translates an entire subtitle list into the target language using
    Senior Translator persona, multi-cloud LLM, and Proper Noun Dictionary.
    """
    if not segments:
        return segments

    if not batch_size:
        batch_size = get_llm_batch_size()

    target_lang_name = TARGET_LANG_NAMES.get(target_lang, target_lang)
    source_lang_name = detect_source_language_name(segments)
    provider = get_active_llm_provider()

    # Load Proper Noun Dictionary
    try:
        dict_map = get_all_dictionary_map()
        logger.info(f"Loaded {len(dict_map)} entries from proper noun dictionary.")
    except Exception as e:
        logger.warning(f"Failed to load dictionary: {e}")
        dict_map = {}

    logger.info(
        f"Starting translation using Provider: [{provider}], "
        f"Source: [{source_lang_name}] -> Target: [{target_lang_name}] ({len(segments)} segments)"
    )

    segments_by_id = {s.get("index") or s.get("id"): s for s in segments}

    checkpoint_map: Dict[int, str] = {}
    if initial_checkpoint:
        checkpoint_map = filter_clean_trans_checkpoint(dict(initial_checkpoint), segments_by_id, target_lang, dict_map)
        logger.info(f"Loaded {len(checkpoint_map)} clean segments from initial checkpoint.")

    total_segments = len(segments)
    total_batches = (total_segments + batch_size - 1) // batch_size
    logger.info(f"Translating {total_segments} segments in {total_batches} batches...")

    translated_segments = [dict(s) for s in segments]

    for i in range(0, total_segments, batch_size):
        batch = translated_segments[i:i + batch_size]
        current_batch_num = (i // batch_size) + 1

        # Check if already cached in clean checkpoint
        all_cached = all(
            (seg.get("index") or seg.get("id")) in checkpoint_map 
            for seg in batch
        )
        if all_cached:
            for seg in batch:
                seg_id = seg.get("index") or seg.get("id")
                seg["original_text"] = seg.get("refined_text") or seg.get("text") or seg.get("raw_text") or ""
                seg["refined_text"] = checkpoint_map[seg_id]
                seg["text"] = checkpoint_map[seg_id]
            if progress_callback:
                progress_callback(current_batch_num, total_batches)
            continue

        try:
            prev_ctx = translated_segments[max(0, i - 3):i]
            result_map = translate_batch(
                batch, target_lang, target_lang_name, source_lang_name, dict_map, prev_context=prev_ctx
            )
            for seg in batch:
                seg_id = seg.get("index") or seg.get("id")
                original = seg.get("refined_text") or seg.get("text") or seg.get("raw_text") or ""
                seg["original_text"] = original
                
                if seg_id in result_map and result_map[seg_id]:
                    trans_text = result_map[seg_id]
                    seg["refined_text"] = trans_text
                    seg["text"] = trans_text
                    if is_valid_translation_result(original, trans_text, target_lang):
                        checkpoint_map[seg_id] = trans_text
                elif seg_id in checkpoint_map:
                    seg["refined_text"] = checkpoint_map[seg_id]
                    seg["text"] = checkpoint_map[seg_id]
                else:
                    fb = translate_single_segment_fallback(seg_id, original, target_lang, target_lang_name, source_lang_name, dict_map)
                    seg["refined_text"] = fb
                    seg["text"] = fb
                    if is_valid_translation_result(original, fb, target_lang):
                        checkpoint_map[seg_id] = fb

            logger.info(f"Translated batch {current_batch_num}/{total_batches}")

            if checkpoint_callback:
                try:
                    checkpoint_callback(checkpoint_map)
                except Exception as cb_err:
                    logger.warning(f"Checkpoint callback failed: {cb_err}")

            if progress_callback:
                progress_callback(current_batch_num, total_batches)

            time.sleep(0.05)
        except Exception as e:
            logger.error(f"Error translating batch {current_batch_num}/{total_batches}: {e}. Retrying individually...")
            for seg in batch:
                seg_id = seg.get("index") or seg.get("id")
                original = seg.get("refined_text") or seg.get("text") or seg.get("raw_text") or ""
                seg["original_text"] = original
                fb = translate_single_segment_fallback(seg_id, original, target_lang, target_lang_name, source_lang_name, dict_map)
                seg["refined_text"] = fb
                seg["text"] = fb
                if is_valid_translation_result(original, fb, target_lang):
                    checkpoint_map[seg_id] = fb
            if progress_callback:
                progress_callback(current_batch_num, total_batches)

    # Final Verification Pass: Ensure ZERO untranslated foreign segments and dictionary accuracy
    untranslated_count = 0
    for seg in translated_segments:
        orig = seg.get("original_text") or seg.get("raw_text") or ""
        cur = seg.get("refined_text") or seg.get("text") or ""
        cur = apply_dictionary_postprocess(orig, cur, dict_map)
        seg["refined_text"] = cur
        seg["text"] = cur

        if not is_valid_translation_result(orig, cur, target_lang):
            untranslated_count += 1
            sid = seg.get("index") or seg.get("id")
            fixed = translate_single_segment_fallback(sid, orig, target_lang, target_lang_name, source_lang_name, dict_map)
            seg["refined_text"] = fixed
            seg["text"] = fixed
            checkpoint_map[sid] = fixed

    if untranslated_count > 0:
        logger.info(f"Completed translation verification pass: corrected {untranslated_count} remaining segments to {target_lang_name}.")
        if checkpoint_callback:
            try:
                checkpoint_callback(checkpoint_map)
            except Exception:
                pass

    return translated_segments
