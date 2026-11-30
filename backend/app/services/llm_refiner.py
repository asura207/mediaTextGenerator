import json
import logging
import re
import time
import unicodedata
from pathlib import Path
from typing import List, Dict, Any, Optional, Callable
import ollama
from app.config import (
    OLLAMA_HOST,
    get_ollama_model,
    get_llm_batch_size,
    get_active_llm_provider,
    get_runtime_settings,
)
from app.database import get_all_dictionary_map
from app.services.llm_provider import chat_completion
from app.services.language_detector import detect_subtitles_language

logger = logging.getLogger(__name__)

_cached_installed_models: List[str] = []
_cached_models_ts: float = 0.0


def resolve_active_ollama_model(client: Optional[ollama.Client] = None) -> str:
    """Returns the configured Ollama model, falling back to an installed model if not yet pulled."""
    global _cached_installed_models, _cached_models_ts
    configured = get_ollama_model()
    now = time.time()
    try:
        if not _cached_installed_models or (now - _cached_models_ts > 15.0):
            c = client or ollama.Client(host=OLLAMA_HOST, timeout=10.0)
            resp = c.list()
            models_list = resp.get("models", []) if isinstance(resp, dict) else getattr(resp, "models", [])
            installed_names = []
            for m in models_list:
                name = m.get("model") or m.get("name") if isinstance(m, dict) else (getattr(m, "model", None) or getattr(m, "name", None))
                if name:
                    installed_names.append(str(name))
            if installed_names:
                _cached_installed_models = installed_names
                _cached_models_ts = now
        if _cached_installed_models:
            if configured in _cached_installed_models or any(n.startswith(configured) for n in _cached_installed_models):
                return configured
            return _cached_installed_models[0]
    except Exception as e:
        logger.warning(f"Could not query installed Ollama models ({e}), falling back to configured '{configured}'")
    return configured

RE_CHINESE = re.compile(r'[\u4e00-\u9fff]')
RE_JAPANESE = re.compile(r'[\u3040-\u30ff\uff65-\uff9f]')
RE_KOREAN = re.compile(r'[\uac00-\ud7af\u3131-\u318e]')
RE_OTHER_FOREIGN = re.compile(r'[\u0400-\u04ff\u0590-\u05ff\u0600-\u06ff\u0900-\u097f\u0e00-\u0e7f\u1ea0-\u1ef9]')
RE_ACCENTED_LATIN = re.compile(r'[\u00c0-\u024f]')
RE_LATIN_CHAR = re.compile(r'[a-zA-Z\u00c0-\u024f]')
RE_LATIN_WORD = re.compile(r'[a-zA-Z\u00c0-\u024f]{2,}')
RE_URL = re.compile(r'^(?:https?://\S+|www\.\S+|[\w\-\.]+\.(?:com|net|org|cc|tv|me|xyz|cn|jp|kr|io|co)\S*)$', re.I)
RE_CJK_PUNCT = re.compile(r'[。，：；“”‘’「」『』【】《》〈〉（）？！]')
RE_MIXED_GIBBERISH = re.compile(r'[\uac00-\ud7af][a-zA-Z]{2,}|[a-z][\uac00-\ud7af]')

SHORT_EN_DICT = {
    "oh": "오",
    "ah": "아",
    "uh": "어...",
    "um": "음...",
    "hmm": "음...",
    "hey": "이봐",
    "hey, um": "저기, 음...",
    "hi": "안녕",
    "hello": "여보세요",
    "yeah": "응",
    "yep": "응",
    "yes": "네",
    "no": "아니",
    "nope": "아니",
    "ok": "알겠어",
    "okay": "알겠어",
    "what": "뭐?",
    "what is that": "저게 뭐야?",
    "what's that": "저게 뭐야?",
    "what's the catch": "조건이 뭐야?",
    "huh": "어?",
    "wait": "잠깐",
    "stop": "멈춰",
    "sorry": "미안해",
    "thanks": "고마워",
    "thank you": "고마워",
    "please": "제발",
    "wow": "와",
    "ooh": "우와",
    "ugh": "으윽",
    "ow": "아얏",
    "bye": "잘 가",
    "goodbye": "안녕히 가세요",
    "come on": "어서",
    "right": "맞아",
    "well": "글쎄",
    "sure": "물론이지",
    "really": "정말?",
    "great": "좋아",
    "good": "좋아",
    "fine": "괜찮아",
    "help": "도와줘",
    "maybe": "아마도",
    "maybe later": "나중에",
    "run": "도망쳐!",
    "enough": "그만!",
    "shut up": "입 닥쳐",
    "get down": "엎드려!",
    "get me": "날 잡아!",
    "kill me": "차라리 날 죽여",
    "how much": "얼마야?",
    "how are you": "어떻게 지내?",
    "you guys okay": "너희들 괜찮아?",
    "are you guys okay": "너희들 괜찮아?",
    "are you okay": "괜찮아?",
    "do you understand": "이해했어?",
    "sweetheart": "자기야",
    "ha-ha": "하하!",
    "haha": "하하!",
    "for vips": "VIP 전용이야",
    "the": "그...",
    "a": "어...",
    "an": "어...",
}

SHORT_CJK_DICT = {
    "好": "좋아",
    "好。": "좋아.",
    "好！": "좋아!",
    "好?": "좋아?",
    "好？": "좋아?",
    "好的": "알겠어",
    "好吧": "그래, 알겠어",
    "好感": "호감",
    "好感…": "호감...",
    "嗯": "응",
    "嗯。": "응.",
    "嗯…": "음...",
    "啊": "아",
    "啊?": "어?",
    "啊？": "어?",
    "啊！": "아!",
    "哦": "오",
    "欸": "어?",
    "欸?": "어?",
    "欸？": "어?",
    "要": "할래",
    "不要": "싫어",
    "快吃": "빨리 먹어",
    "吃不吃": "먹을래, 말래?",
    "吃不吃不": "먹을 거야, 말 거야?",
    "放开": "놔!",
    "放開": "놔!",
    "起來": "일어나",
    "起来": "일어나",
    "還在嗎": "아직 있어?",
    "還在嗎?": "아직 있어?",
    "还在吗": "아직 있어?",
    "还在吗?": "아직 있어?",
    "那是什么": "그게 뭐야?",
    "那是什么?": "그게 뭐야?",
    "那裡": "저기",
    "在那裡": "저기에 있어",
    "今天是": "오늘은...",
    "的": "...",
    "還": "아직...",
    "还": "아직...",
    "點": "조금",
    "点": "조금",
    "原": "원래...",
    "宮": "궁",
    "舐": "핥아...",
    "素": "그냥...",
    "もしもし": "여보세요?",
    "もしもーし": "여보세요~",
    "ちょっと": "잠깐만",
    "ねえ": "저기",
    "ねぇ": "저기",
    "うん": "응",
    "はい": "네",
    "いいえ": "아니",
    "なに": "뭐?",
    "何": "뭐?",
    "なに?": "뭐?",
    "何?": "뭐?",
    "え": "어?",
    "え?": "어?",
    "えっ": "어?",
    "ええ": "응",
    "あ": "아",
    "あっ": "아!",
    "ああ": "아아",
    "ん": "음",
    "ん?": "응?",
    "大丈夫ですか": "괜찮아요?",
    "大丈夫ですか?": "괜찮아요?",
    "大丈夫": "괜찮아",
    "大丈夫?": "괜찮아?",
    "お願いがあるんだよ": "부탁이 하나 있어",
    "気に入らない": "마음에 안 들어",
    "気に入らねえ": "마음에 안 들어",
    "気に入らねえんだよ": "마음에 안 든다고",
    "グリグリ": "빙글빙글",
    "なめた?": "얕보는 거야?",
    "やっぱね": "역시 그렇네",
    "気持ちいい": "기분 좋아",
    "ちゃんと我慢できる?": "제대로 참을 수 있겠어?",
    "ちにしてよ": "그렇게 해 줘",
    "多少钱?": "얼마예요?",
    "せよおい": "이봐!",
    "よいしょ": "영차",
    "かわいい": "귀여워",
    "ヘラー?": "무슨 일이야?",
    "あ、これ": "아, 이거",
    "りょっと?": "잠깐?",
    "体": "몸",
    "焼けるよ、こんこな": "다 타버리겠어",
    "あっち行け": "저리로 가!",
    "るでしょ": "그렇잖아?",
    "へー、変態": "헤에, 변태 같으니",
    # Moans, Groans, Screams, Sighs, and Non-verbal Expressions
    "あっ": "앗!",
    "ああっ": "아앗!",
    "ああ…": "아아...",
    "あぁ": "아아...",
    "あぁ…": "아아...",
    "うっ": "윽!",
    "うぅ": "으으...",
    "うぅ…": "으으...",
    "うああ": "으아아!",
    "うわっ": "으왓!",
    "んっ": "음!",
    "んん": "응...",
    "んん…": "응...",
    "んー": "음~",
    "きゃあ": "꺄악!",
    "きゃー": "꺄아~",
    "きゃっ": "꺅!",
    "はぁ": "하아...",
    "はぁ…": "하아...",
    "はあ": "하아...",
    "ふぅ": "후우...",
    "ふー": "후~",
    "いや": "싫어!",
    "いやぁ": "싫어어...",
    "いやっ": "싫어!",
    "ダメ": "안 돼!",
    "だめ": "안 돼!",
    "だめ…": "안 돼...",
    "痛い": "아파!",
    "いたい": "아파!",
    "痛い…": "아파...",
    "すごい": "대단해...",
    "すごっ": "대단해!",
    "やめて": "그만해!",
    "やめて…": "그만해...",
    "やめろ": "그만둬!",
    "待って": "기다려!",
    "まって": "기다려!",
    "イク": "갈 것 같아...",
    "いく": "갈 것 같아...",
    "いっちゃう": "가버려...",
}

KANA_TO_HANGUL = {
    'あ': '아', 'い': '이', 'う': '우', 'え': '에', 'お': '오',
    'か': '카', 'き': '키', 'く': '쿠', 'け': '케', 'こ': '코',
    'さ': '사', 'し': '시', 'す': '스', 'せ': '세', 'そ': '소',
    'た': '타', 'ち': '치', 'つ': '츠', 'て': '테', 'と': '토',
    'な': '나', 'に': '니', 'ぬ': '누', 'ね': '네', 'の': '노',
    'は': '하', 'ひ': '히', 'ふ': '후', 'へ': '헤', 'ほ': '호',
    'ま': '마', 'み': '미', 'む': '무', 'め': '메', 'も': '모',
    'や': '야', 'ゆ': '유', 'よ': '요',
    'ら': '라', 'り': '리', 'る': '루', 'れ': '레', 'ろ': '로',
    'わ': '와', 'を': '오', 'ん': '음',
    'が': '가', 'ぎ': '기', 'ぐ': '구', 'げ': '게', 'ご': '고',
    'ざ': '자', 'じ': '지', 'ず': '즈', 'ぜ': '제', 'ぞ': '조',
    'だ': '다', 'ぢ': '지', 'づ': '즈', 'で': '데', 'ど': '도',
    'ば': '바', 'び': '비', 'ぶ': '부', 'べ': '베', 'ぼ': '보',
    'ぱ': '파', 'ぴ': '피', 'ぷ': '푸', 'ぺ': '페', 'ぽ': '포',
    'っ': '', 'ー': '~',
    'ア': '아', 'イ': '이', 'ウ': '우', 'エ': '에', 'オ': '오',
    'カ': '카', 'キ': '키', 'ク': '쿠', 'ケ': '케', 'コ': '코',
    'サ': '사', 'シ': '시', 'ス': '스', 'セ': '세', 'ソ': '소',
    'タ': '타', 'チ': '치', 'ツ': '츠', 'テ': '테', 'ト': '토',
    'ナ': '나', 'ニ': '니', 'ヌ': '누', 'ネ': '네', 'ノ': '노',
    'ハ': '하', 'ヒ': '히', 'フ': '후', 'ヘ': '헤', 'ホ': '호',
    'マ': '마', 'ミ': '미', 'ム': '무', 'メ': '메', 'モ': '모',
    'ヤ': '야', 'ユ': '유', 'ヨ': '요',
    'ラ': '라', 'リ': '리', 'ル': '루', 'レ': '레', 'ロ': '로',
    'ワ': '와', 'ヲ': '오', 'ン': '음',
    'ガ': '가', 'ギ': '기', 'グ': '구', 'ゲ': '게', 'ゴ': '고',
    'ザ': '자', 'ジ': '지', 'ズ': '즈', 'ゼ': '제', 'ゾ': '조',
    'ダ': '다', 'ヂ': '지', 'ヅ': '즈', 'デ': '데', 'ド': '도',
    'バ': '바', 'ビ': '비', 'ブ': '부', 'ベ': '베', 'ボ': '보',
    'パ': '파', 'ピ': '피', 'プ': '푸', 'ペ': '페', 'ポ': '포',
    'ッ': '',
}

_CJK_PUNCT_TRANS = str.maketrans({
    "。": ". ",
    "，": ", ",
    "、": ", ",
    "：": ": ",
    "；": "; ",
    "？": "?",
    "！": "!",
    "〜": "~",
    "～": "~",
    "（": "(",
    "）": ")",
    "「": '"',
    "」": '"',
    "『": '"',
    "』": '"',
    "“": '"',
    "”": '"',
    "‘": "'",
    "’": "'",
    "【": "[",
    "】": "]",
    "《": "<",
    "》": ">",
    "〈": "<",
    "〉": ">",
    "・": "·",
})

_KANA_DIGRAPH_TO_HANGUL = {
    "ちゃん": "짱", "チャン": "짱",
    "くん": "군", "クン": "군",
    "さん": "상", "サン": "상",
    "きゃ": "캬", "きゅ": "큐", "きょ": "쿄",
    "しゃ": "샤", "しゅ": "슈", "しょ": "쇼",
    "ちゃ": "차", "ちゅ": "추", "ちょ": "초",
    "にゃ": "냐", "にゅ": "뉴", "にょ": "뇨",
    "ひゃ": "햐", "ひゅ": "휴", "ひょ": "효",
    "みゃ": "먀", "みゅ": "뮤", "みょ": "묘",
    "りゃ": "랴", "りゅ": "류", "りょ": "료",
    "ぎゃ": "갸", "ぎゅ": "규", "ぎょ": "교",
    "じゃ": "자", "じゅ": "주", "じょ": "조",
    "びゃ": "뱌", "びゅ": "뷰", "びょ": "뵤",
    "ぴゃ": "퍄", "ぴゅ": "퓨", "ぴょ": "표",
    "キャ": "캬", "キュ": "큐", "キョ": "쿄",
    "シャ": "샤", "シュ": "슈", "ショ": "쇼",
    "チャ": "차", "チュ": "추", "チョ": "초",
    "ニャ": "냐", "ニュ": "뉴", "ニョ": "뇨",
    "ヒャ": "햐", "ヒュ": "휴", "ヒョ": "효",
    "ミャ": "먀", "ミュ": "뮤", "ミョ": "묘",
    "リャ": "랴", "リュ": "류", "リョ": "료",
    "ギャ": "갸", "ギュ": "규", "ギョ": "교",
    "ジャ": "자", "ジュ": "주", "ジョ": "조",
    "ビャ": "뱌", "ビュ": "뷰", "ビョ": "뵤",
    "ピャ": "퍄", "ピュ": "퓨", "ピョ": "표",
    "ティ": "티", "ディ": "디", "ファ": "파", "フィ": "피", "フェ": "페", "フォ": "포",
}


def normalize_cjk_punctuation(text: str) -> str:
    """Converts CJK fullwidth punctuation to standard ASCII/Korean punctuation without destroying text."""
    if not text:
        return ""
    s = str(text).translate(_CJK_PUNCT_TRANS)
    return re.sub(r"[ \t]+", " ", s).strip()


def transliterate_kana_to_hangul(text: str) -> Optional[str]:
    """Transliterates short pure-Kana Japanese names/honorifics (e.g. 'ユメちゃん', 'ゆめちゃん') into Hangul."""
    s = normalize_cjk_punctuation(text)
    if not s:
        return None
    # Only apply if no Kanji/Hanzi or Latin letters exist (strictly Kana + punctuation/spaces)
    if RE_CHINESE.search(s) or RE_LATIN_CHAR.search(s):
        return None
    if not RE_JAPANESE.search(s):
        return None
    s_stripped = s.strip(" .?!~…-\"'")
    # Prevent transliterating general Hiragana words/sentences (like 'もしもーし' -> '모시모시') into nonsense Hangul;
    # only allow Katakana words or short names with honorifics (ちゃん/くん/さん/さま) up to 7 chars.
    has_katakana = bool(re.search(r"[\u30a1-\u30fa]", s_stripped))
    has_name_honorific = bool(re.search(r"(?:ちゃん|くん|さん|さま|チャン|クン|サン)$", s_stripped))
    if not has_katakana and not has_name_honorific and len(s_stripped) > 2:
        return None
    if len(s_stripped) > 8:
        return None
    out: List[str] = []
    i = 0
    n = len(s)
    while i < n:
        matched = False
        for size in (3, 2):
            if i + size <= n and s[i:i + size] in _KANA_DIGRAPH_TO_HANGUL:
                out.append(_KANA_DIGRAPH_TO_HANGUL[s[i:i + size]])
                i += size
                matched = True
                break
        if matched:
            continue
        ch = s[i]
        if ch in KANA_TO_HANGUL:
            out.append(KANA_TO_HANGUL[ch])
        elif not unicodedata.category(ch).startswith("L"):
            out.append(ch)
        else:
            return None
        i += 1
    res = re.sub(r"\s+", " ", "".join(out)).strip()
    return res if RE_KOREAN.search(res) else None

AI_META_PATTERNS = re.compile(
    r'(번역\s*결과|번역할\s*수\s*없|번역해\s*드릴|번역해\s*드리|번역\s*작업을|번역이\s*필요|번역을\s*어떻게|번역하겠|번역하면|번역하자면|번역\s*불가능|'
    r'변환해\s*드릴|변환\s*가능한|바꿔볼까요|바꾼\s*거예요|바꿔\s*말할|표현하면|표현할\s*수|표현입니다|표현이에요|표현은|표현으로는|표현하자면|표현하려는|'
    r'자연스러운\s*표현|일상적인\s*표현|한국어\s*표현|해석하면|정도가\s*될\s*것|정도가\s*자연스러|요구하신다면|원문의|말할\s*수\s*있습니다|'
    r'의미인\s*것|입력해\s*주세|입력하신|입력하셨|'
    r'제공하도록|요청해\s*주|내용이\s*안\s*나와|내용을\s*추론|내용이\s*더\s*필요|'
    r'정보가\s*필요|문맥이\s*필요|구체적인\s*문장|구체적인\s*내용|구체적으로\s*물어|주어진\s*텍스트|원본의\s*전체|자막\s*본문|'
    r'수정해\s*드릴|수정하겠|'
    r'구어체|문어체|순수한?\s*한글|한국어\s*문장|한국어\s*버전|다른\s*버전|일본어\s*문자|중국어\s*문자|단일\s*중국어|'
    r'예를\s*들어|다음과\s*같이|정리하면|원문을\s*읽다|추론하기\s*어렵|대응되는\s*단어가\s*없|예쁜\s*주제로|'
    r'의미\s*있는\s*내용을\s*포함|어떤\s*말을\s*하려는|문장이\s*너무\s*짧|텍스트가\s*너무\s*짧)'
)


def is_ellipsis_only(text: str) -> bool:
    """Returns True if text is empty or consists only of dots/ellipsis/tildes/dashes."""
    s = str(text or "").strip()
    if not s:
        return True
    return bool(re.fullmatch(r"[\.\…\s~〜ー\-]+", s))


def fast_translate_short(raw_text: str) -> str:
    """Directly converts common 1-3 char CJK/English tokens, repeated interjections, Kana stutters, or URLs."""
    raw_s = (raw_text or "").strip()
    if not raw_s:
        return ""
    if raw_s in ("ー", "〜", "~", "-", "…", "..."):
        return "~" if raw_s in ("ー", "〜", "~", "-") else "..."
    if raw_s in SHORT_CJK_DICT:
        return SHORT_CJK_DICT[raw_s]
    raw_no_punct = raw_s.strip(" .?!~…。，！？、\"'")
    if raw_no_punct in SHORT_CJK_DICT:
        suffix = "?" if ("?" in raw_s or "？" in raw_s) else ("!" if ("!" in raw_s or "！" in raw_s) else "")
        base = SHORT_CJK_DICT[raw_no_punct].rstrip(".?!")
        return (base + suffix) if base else "..."
    # Also match elongated Japanese Kana variants (e.g., 'もしもーし。' -> 'もしもし' -> '여보세요?')
    raw_deelongated = re.sub(r"[ー〜~]+", "", raw_no_punct)
    if raw_deelongated and raw_deelongated in SHORT_CJK_DICT:
        suffix = "?" if ("?" in raw_s or "？" in raw_s) else ("!" if ("!" in raw_s or "！" in raw_s) else "")
        base = SHORT_CJK_DICT[raw_deelongated].rstrip(".?!")
        return (base + suffix) if base else "..."
    en_key = re.sub(r"\s+", " ", raw_no_punct.lower()).strip()
    if en_key in SHORT_EN_DICT:
        suffix = "?" if "?" in raw_s else ("!" if "!" in raw_s else ("..." if raw_s.endswith("...") else "."))
        base = SHORT_EN_DICT[en_key].rstrip(".?!")
        if SHORT_EN_DICT[en_key].endswith(("?", "!", "...")):
            return SHORT_EN_DICT[en_key]
        return (base + suffix) if (base and suffix in ("?", "!", "...")) else (base or "...")
    # Handle repeated short English words like "Hey! Hey!", "Hello? Hello?", "please please please"
    tokens = [t.strip(" .?!~…,;\"'").lower() for t in re.split(r"[\s,?!.!]+", raw_s) if t.strip(" .?!~…,;\"'")]
    if 2 <= len(tokens) <= 4 and len(set(tokens)) == 1 and tokens[0] in SHORT_EN_DICT:
        unit = SHORT_EN_DICT[tokens[0]].rstrip(".?!")
        sep = "! " if "!" in raw_s else ("? " if "?" in raw_s else ", ")
        end_p = "!" if "!" in raw_s else ("?" if "?" in raw_s else "")
        return sep.join([unit] * len(tokens)) + end_p
    if re.match(r'^[\w\-\.]+\.(?:com|net|org|cc|tv|me|xyz|cn|jp|kr)\b', raw_s, re.I):
        return raw_s
    if 1 <= len(raw_no_punct) <= 2 and all(ch in KANA_TO_HANGUL for ch in raw_no_punct):
        ko = "".join(KANA_TO_HANGUL[ch] for ch in raw_no_punct)
        return ko if ko else "..."
    return ""


def is_ai_meta_response(raw_text: str, text: str) -> bool:
    """Detects AI conversational refusals, meta-explanations, or multi-option dumps."""
    if not text:
        return False
    s = str(text).strip()
    if AI_META_PATTERNS.search(s):
        return True
    raw_clean = str(raw_text or "").strip()
    if 0 < len(raw_clean) <= 3 and len(s) > 18:
        return True
    if len(raw_clean) > 3 and len(s) > max(50, int(len(raw_clean) * 3.5)):
        return True
    return False


def _is_hangul_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0xAC00 <= code <= 0xD7AF
        or 0x1100 <= code <= 0x11FF
        or 0x3130 <= code <= 0x318F
        or 0xA960 <= code <= 0xA97F
        or 0xD7B0 <= code <= 0xD7FF
    )


def _has_any_unicode_letter(text: str) -> bool:
    return any(unicodedata.category(ch).startswith("L") for ch in (text or ""))


def _has_non_korean_unicode_script(text: str) -> bool:
    """
    Returns True if text contains ANY Unicode letter outside Hangul and ASCII Latin
    (covers Japanese, Chinese, Cyrillic, Greek, Arabic, Hebrew, Thai, Devanagari,
    Georgian, Armenian, Khmer, Myanmar, Ethiopic, accented Latin, etc.).
    """
    for ch in text or "":
        if unicodedata.category(ch).startswith("L"):
            if not _is_hangul_char(ch) and not (ch.isascii() and ch.isalpha()):
                return True
    return False


def _strip_non_korean_unicode_letters(text: str) -> str:
    return "".join(
        ch for ch in (text or "")
        if not (unicodedata.category(ch).startswith("L") and not _is_hangul_char(ch) and not (ch.isascii() and ch.isalpha()))
    )


def is_clean_korean_line(line: str, raw_text: str = "") -> bool:
    """Checks that a single candidate line is clean Korean without foreign scripts or AI meta-talk."""
    if not line or not line.strip():
        return False
    s = line.strip()
    if _has_non_korean_unicode_script(s):
        return False
    if RE_CJK_PUNCT.search(s) or '""' in s or "''" in s or "\n" in s:
        return False
    if RE_MIXED_GIBBERISH.search(s):
        return False
    if is_ai_meta_response(raw_text, s):
        return False
    if not RE_KOREAN.search(s):
        return False
    ko_chars = len(RE_KOREAN.findall(s))
    s_no_acronyms = re.sub(r'\b[A-Z0-9]{2,5}(?=[\s\.,?!:;\"\'\)\]\-]|$|[가-힣])', ' ', s)
    latin_chars = len(re.findall(r'[a-zA-Z]', s_no_acronyms))
    if (ko_chars + latin_chars) > 0 and (ko_chars / (ko_chars + latin_chars)) < 0.6:
        return False
    return True


def _sanitize_single_subtitle_line(raw_s: str, text: str) -> str:
    """Cleans a single subtitle line by normalizing CJK punctuation, stripping empty quotes, and removing AI meta-notes."""
    if not text or not str(text).strip():
        return fast_translate_short(raw_s)

    s = normalize_cjk_punctuation(str(text).strip())
    has_bullet = bool(re.match(r"^(?:[-―—•·]+\s*)+", s)) or bool(re.match(r"^(?:[-―—•·]+\s*)+", raw_s))
    s_core = re.sub(r"^(?:[-―—•·]+\s*)+", "", s).strip()
    raw_core = re.sub(r"^(?:[-―—•·]+\s*)+", "", raw_s).strip()

    has_mess = bool(
        RE_CJK_PUNCT.search(s_core)
        or '""' in s_core
        or "''" in s_core
        or "\n" in s_core
        or is_ai_meta_response(raw_core, s_core)
        or _has_non_korean_unicode_script(s_core)
        or RE_MIXED_GIBBERISH.search(s_core)
    )
    if not has_mess:
        return f"- {s_core}" if (has_bullet and "\n" in raw_s) else s_core

    # 1. Check fast dictionary for known short CJK/Kana/EN tokens
    fast_hit = fast_translate_short(raw_core)
    if fast_hit:
        return fast_hit

    # 2. Strip parenthetical AI notes & common prefixes ("번역 결과:")
    # Do NOT strip non-Korean CJK/foreign letters here so that Chinese/Japanese leaks are caught by is_valid_korean_result and retried properly
    s_clean = re.sub(r'\((?:번역|요청|자연스럽|순수|구어체|결과|원문|의미)[^)]*\)', ' ', s_core)
    s_clean = re.sub(r'^(?:번역\s*결과|번역|교정\s*결과|수정\s*결과|결과)\s*[:：]\s*', '', s_clean.strip())

    # 3. Extract quoted Korean candidates (e.g. “혼자 하는 일도”)
    quoted_candidates = re.findall(r'[“"「『\']([^”"」』\'\n]{1,50})[”"」』\']', s_clean)
    valid_quoted = []
    for qc in quoted_candidates:
        qc_clean = RE_CJK_PUNCT.sub(' ', qc).strip(" .,?!:;~-\"'")
        qc_clean = re.sub(r'\s+', ' ', qc_clean).strip()
        if qc_clean and is_clean_korean_line(qc_clean, raw_core):
            if qc.strip().endswith(("?", "？")) and not qc_clean.endswith("?"):
                qc_clean += "?"
            elif qc.strip().endswith(("!", "！")) and not qc_clean.endswith("!"):
                qc_clean += "!"
            valid_quoted.append(qc_clean)

    # 4. Split by lines and CJK punctuation delimiters (。，：；\n / -> / →)
    parts = re.split(r'[\n\r]+|[。，：；]+|->|→|\s+또는\s+', s_clean)
    valid_parts = []
    for p in parts:
        p_str = p.strip()
        p_str = re.sub(r'^(?:번역\s*결과|번역|예|예를\s*들어|결과)\s*[:：]?\s*', '', p_str)
        p_str = p_str.strip(' "\'“”‘’「」『』【】()[]-•*.,:;?!？，。：；')
        p_str = re.sub(r'\s+', ' ', p_str).strip()
        if not p_str:
            continue
        if is_clean_korean_line(p_str, raw_core):
            if p.strip().endswith(("?", "？")) and not p_str.endswith("?"):
                p_str += "?"
            elif p.strip().endswith(("!", "！")) and not p_str.endswith("!"):
                p_str += "!"
            valid_parts.append(p_str)

    if valid_parts:
        return valid_parts[0]
    if valid_quoted:
        return valid_quoted[0]

    return fast_translate_short(raw_core) or "..."


def sanitize_subtitle_text(raw_text: str, text: str) -> str:
    """
    Cleans LLM output while preserving 2-line speaker structure (- Line 1\n- Line 2)
    when the source segment itself was a 2-line subtitle.
    """
    raw_s = str(raw_text or "").strip()
    s = str(text or "").strip()
    if "\n" in raw_s and "\n" in s:
        raw_lines = [l.strip() for l in raw_s.splitlines() if l.strip()]
        out_lines = [l.strip() for l in s.splitlines() if l.strip()]
        cleaned_pair = []
        for idx, ol in enumerate(out_lines[:2]):
            rl = raw_lines[idx] if idx < len(raw_lines) else raw_lines[-1]
            c_line = _sanitize_single_subtitle_line(rl, ol)
            c_line = re.sub(r"^(?:[-―—•·]+\s*)+", "", c_line).strip()
            if c_line:
                cleaned_pair.append(c_line)
        if len(cleaned_pair) == 2:
            if any(re.match(r"^(?:[-―—•·]+\s*)+", l) for l in raw_lines + out_lines):
                return f"- {cleaned_pair[0]}\n- {cleaned_pair[1]}"
            return f"{cleaned_pair[0]}\n{cleaned_pair[1]}"
        elif len(cleaned_pair) == 1:
            return cleaned_pair[0]
    return _sanitize_single_subtitle_line(raw_s, s)

RE_SRT_TAG = re.compile(r"</?[ibuIBU]>|<font[^>]*>|</font>|\{\\an\d\}")


def _has_korean_batchim(word: str) -> Optional[bool]:
    """Returns True if the last Hangul syllable of word has a final consonant (받침), False if not, None if not Hangul."""
    w = RE_SRT_TAG.sub("", str(word or "")).strip()
    if not w:
        return None
    last_ch = w[-1]
    code = ord(last_ch)
    if 0xAC00 <= code <= 0xD7A3:
        return ((code - 0xAC00) % 28) != 0
    return None


def _harmonize_korean_josa(text: str, target_word: str) -> str:
    """Fixes Korean postpositions (은/는, 이/가, 을/를, 과/와) immediately following a replaced proper noun."""
    has_batchim = _has_korean_batchim(target_word)
    if has_batchim is None:
        return text
    esc = re.escape(target_word)
    if has_batchim:
        # Word ends with batchim: 는->은, 가->이, 를->을, 와->과
        josa_map = {"는": "은", "가": "이", "를": "을", "와": "과"}
    else:
        # Word ends without batchim: 은->는, 이->가, 을->를, 과->와
        josa_map = {"은": "는", "이": "가", "을": "를", "과": "와"}

    def _repl(m: re.Match) -> str:
        j = m.group(1)
        return f"{target_word}{josa_map.get(j, j)}"

    pattern = rf"{esc}(은|는|이|가|을|를|과|와)(?![가-힣])"
    return re.sub(pattern, _repl, text)


def _match_proper_noun_in_text(src: str, text: str) -> bool:
    """
    Checks whether a proper noun `src` genuinely appears in `text` without false partial-word matches.
    - For ASCII words, enforces word boundaries (?<![A-Za-z0-9_])...(?![A-Za-z0-9_]).
    - For short capitalized ASCII words (<= 3 chars like 'Al', 'In', 'An', 'Ed'), enforces case-sensitive match
      so common lowercase words ('in', 'an') are never falsely matched.
    """
    if not src or not text:
        return False
    clean_text = RE_SRT_TAG.sub(" ", text)
    if src.isascii() and any(ch.isalpha() for ch in src):
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(src)}(?:'s)?(?![A-Za-z0-9_])"
        flags = 0 if (len(src) <= 3 and src[0].isupper()) else re.IGNORECASE
        return bool(re.search(pattern, clean_text, flags=flags))
    return src in clean_text


def apply_dictionary_postprocess(orig_text: str, trans_text: str, dict_map: Dict[str, str]) -> str:
    """
    Ensures registered proper nouns are accurately mapped into the refined text:
    - Sorts dictionary keys by length descending so multi-word proper nouns match before shorter substrings.
    - Uses word-boundary matching for ASCII proper nouns to prevent false partial-word replacements.
    - Harmonizes trailing Korean particles (은/는, 이/가, 을/를, 과/와) after replacement.
    """
    if not orig_text or not trans_text or not dict_map:
        return trans_text
    res = trans_text
    # Sort longest source words first to prevent partial overshadowing
    sorted_items = sorted(dict_map.items(), key=lambda kv: len(kv[0] or ""), reverse=True)
    for src, tgt in sorted_items:
        if not src or not tgt:
            continue
        if not _match_proper_noun_in_text(src, orig_text):
            continue
        if src.isascii() and any(ch.isalpha() for ch in src):
            pattern = rf"(?<![<A-Za-z0-9_/]){re.escape(src)}(?:'s)?(?![A-Za-z0-9_>])"
            flags = 0 if (len(src) <= 3 and src[0].isupper()) else re.IGNORECASE
            if re.search(pattern, res, flags=flags):
                res = re.sub(pattern, tgt, res, flags=flags)
                res = _harmonize_korean_josa(res, tgt)
        else:
            if src in res:
                res = res.replace(src, tgt)
                res = _harmonize_korean_josa(res, tgt)
    return res


def detect_batch_source_language(segments: List[Dict[str, Any]]) -> str:
    """Detects dominant source language across all world languages via language_detector."""
    try:
        if segments:
            ko_seg_cnt = sum(
                1 for s in segments
                if RE_KOREAN.search(str(s.get("raw_text") or s.get("text") or s.get("refined_text") or ""))
            )
            if (ko_seg_cnt / len(segments)) >= 0.60:
                return "한국어"
        info = detect_subtitles_language(segments)
        code = info.get("code", "unknown")
        name = info.get("name", "")
        if code == "ko":
            return "한국어"
        if code != "unknown" and name:
            return name.split(" (")[0].strip() or code
    except Exception:
        pass
    return "외국어"


def build_refiner_dict_section(batch_segments: List[Dict[str, Any]], dict_map: Dict[str, str]) -> str:
    """Builds [고유명사 사전] section for matched terms in the batch using boundary-aware matching."""
    if not dict_map:
        return ""
    matched: Dict[str, str] = {}
    sorted_items = sorted(dict_map.items(), key=lambda kv: len(kv[0] or ""), reverse=True)
    for s in batch_segments:
        txt = str(s.get("raw_text") or s.get("text") or s.get("refined_text") or "")
        for src, tgt in sorted_items:
            if src and tgt and _match_proper_noun_in_text(src, txt):
                matched[src] = tgt
    if not matched:
        return ""
    lines = ["\n[고유명사 사전 (원문 -> 한국어 지정 번역 단어)]"]
    for src, tgt in matched.items():
        lines.append(f"- {src} -> {tgt}")
    return "\n".join(lines)


SYSTEM_PROMPT = """당신은 20년 차 이상의 경력을 가진 베테랑 다국어(영어·일본어·중국어·유럽어 등 모든 외국어) 전문 시니어 영상 번역가이자 한국어 구어체 자막 작가입니다.
Whisper 음성인식(STT) 모델이 추출한 자막 세그먼트 목록을 전달받게 됩니다. STT 원문이 영어, 일본어, 중국어, 러시아어, 스페인어, 프랑스어 등 어떤 외국어이든 최종 출력은 반드시 100% 자연스러운 한국어(한글) 일상 구어체 자막이어야 합니다.
단어를 1:1로 치환한 기계적 직역이나 딱딱한 문어체를 절대 피하고, 한국인이 실제 영화·드라마·일상 대화에서 말하는 것처럼 매끄럽고 생생한 구어체로 번역하세요.

[핵심 번역 및 자연스러운 구어체 지침]
1. **모든 외국어의 기계적 직역 금지 & 한국어 일상 구어체(대화체) 의역 필수**:
   - 외국어 문장 구조(영어의 무생물 주어·수동태·관계절, 중국어의 한자어 직역, 일본어의 명사절 종결 등)를 그대로 따라가는 어색한 번역투('~하는 것이다', '~되어진다', '~에 있어서', '당신의 ~', '그것은 ~')를 절대 쓰지 마세요.
   - 한국어 대화에서는 불필요한 주어/대명사('그는', '그녀는', '당신은', '그것은', '나의')를 자연스럽게 생략하거나 상황에 맞는 호칭으로 바꾸고, 호흡이 자연스러운 구어체 종결어미('~잖아', '~거든', '~라고', '~할게', '~네', '~지', '~야?')를 사용하세요.
   - **[영어(English) 구어체 의역 예시]**:
     * "What brings you here?" -> (X) "무엇이 당신을 여기로 데려왔나요?" / (O) "여긴 어쩐 일이야?"
     * "It doesn't make any sense." -> (X) "그것은 어떤 의미도 만들지 않아." / (O) "말도 안 되는 소리야."
     * "Don't get me wrong." -> (X) "나를 잘못 이해하지 마." / (O) "오해하지 마."
     * "I got your back." -> (X) "내가 네 등을 잡았어." / (O) "내가 뒤를 봐줄게."
     * "You've got to be kidding me." -> (X) "너는 나를 놀리는 것이 틀림없어." / (O) "장난하는 거지, 지금?"
     * "Come on, give me a break." -> (X) "어서, 나에게 휴식을 줘." / (O) "제발, 적당히 좀 해."
   - **[중국어(Chinese) 구어체 의역 예시]**:
     * "你算什么东西？" -> (X) "너는 어떤 물건으로 계산되니?" / (O) "네까짓 게 뭔데?"
     * "怎么回事？" -> (X) "어떻게 돌아가는 일이지?" / (O) "어떻게 된 일이야?"
     * "别往心里去" -> (X) "마음속으로 가지 마" / (O) "마음에 담아두지 마"
     * "有话直说" -> (X) "말이 있으면 곧게 말해" / (O) "할 말 있으면 터놓고 해"
   - **[일본어(Japanese) 구어체 의역 예시]**:
     * "気に入らねえんだよ" -> (X) "안 좋아하는 거야" / (O) "마음에 안 든다고"
     * "切り札はこちらにある" -> (X) "결전 카드가 여기 있어" / (O) "비장의 카드는 이쪽에 있어"
     * "大きな借りを作っちゃったわね" -> (X) "큰 빚을 만들고 말았네" / (O) "큰 신세를 지고 말았네"
     * "頭に血が昇ってるみたいだな" -> (X) "머리가 뜨거워 보이는데" / (O) "머리에 피가 좀 쏠린 모양이군"
     * "それを有効に使うことだな" -> (X) "그것을 유용하게 사용하는 거지" / (O) "그걸 잘 써먹어야겠지"
     * "もしもーし" -> (X) "모시모시" / (O) "여보세요~"
2. **화자 간 말투(반말/존댓말) 일관성 및 대사 흐름 유지**:
   - 앞뒤 대사 맥락을 파악해 같은 화자가 문장마다 반말('괜찮아?')과 존댓말('부탁이 있어요')을 어색하게 오가지 않도록 화자 관계와 상황에 맞는 일관된 어미를 유지하세요.
3. **인명·고유명사 음차 및 어휘 자연화**:
   - 외국어 인명·지명(예: Harry->해리, Becca->베카, 春菜->하루나, 遥香->하루카, 冴羽獠->사에바 료)은 뜻을 번역하거나 중국어식 한자음('춘나' 등)으로 읽지 말고 원어 발음대로 자연스럽게 한글 표기하세요(고유명사 사전에 등록된 경우 사전 표기 최우선).
   - 일상·신체·성인·속어 어휘(예: おっぱい->가슴, エッチ->야한 짓/섹스, 人妻->유부녀, 小娘->계집애/꼬맹이, bastard->자식/개자식, badass->상남자/끝내주는 녀석)를 문맥에 맞는 자연스러운 한국어 구어체로 번역하세요.
4. **모든 외국어 100% 순수 한국어 한글(가-힣) 출력 — 한자·가나·영문 잔류 절대 금지**:
   - 출력에 중국어 한자(간체/번체), 일본어 히라가나/가타카나, 번역되지 않은 영단어를 단 한 글자도 남기지 마세요.
5. **감탄사, 비명, 신음, 숨소리 100% 보존 및 세그먼트 번호(id) 1:1 유지**:
   - 감탄사·신음·호흡('앗!', '아아...', '으윽!', '하아...', '음...')은 생략하지 말고 자연스러운 한국어로 1:1 살려두세요.
   - 전달받은 세그먼트의 번호(id)와 개수를 정확히 1:1로 유지하세요.

[올바른 한국어 JSON 출력 예시]
{
  "subtitles": [
    {"id": 1, "text": "여보세요? 거기 누구 있어요?"},
    {"id": 2, "text": "이봐, 내 방식대로 처리하게 해 달라고."}
  ]
}

[출력 형식]
설명이나 인사말 없이 반드시 아래와 같은 순수 한국어 JSON 객체 형식으로만 응답하세요:
{
  "subtitles": [
    {"id": 1, "text": "자연스러운 구어체 한국어 자막 문장"}
  ]
}
"""

def is_foreign_text(text: str) -> bool:
    """Checks if text contains any non-Korean foreign script or untranslated Latin words."""
    if not text:
        return False
    s = RE_SRT_TAG.sub(" ", str(text).strip())
    if _has_non_korean_unicode_script(s):
        return True
    if not RE_URL.match(s) and RE_LATIN_WORD.search(s):
        return True
    return False

def _strip_allowed_dict_latin(text: str, dict_map: Optional[Dict[str, str]]) -> str:
    """Removes SRT formatting tags and dictionary-registered Latin targets before checking for leftover untranslated English."""
    cleaned = RE_SRT_TAG.sub(" ", text)
    if not dict_map:
        return cleaned
    for tgt in dict_map.values():
        if tgt and any(ch.isascii() and ch.isalpha() for ch in tgt):
            cleaned = re.sub(re.escape(tgt), " ", cleaned, flags=re.IGNORECASE)
    return cleaned

def is_valid_korean_result(original: str, result: str, dict_map: Optional[Dict[str, str]] = None) -> bool:
    """
    Verifies that the result is translated into clean Korean Hangul regardless of STT source language
    across all world Unicode scripts, with zero untranslated foreign text or AI meta-talk.
    Supports legitimate 2-line speaker subtitles when the original segment was 2 lines.
    """
    if not result or not str(result).strip():
        return False
    res_str = str(result).strip()
    orig_str = str(original or "").strip()

    if "\n" in res_str:
        res_lines = [l.strip() for l in res_str.splitlines() if l.strip()]
        if "\n" not in orig_str or len(res_lines) > 2:
            return False
        orig_lines = [l.strip() for l in orig_str.splitlines() if l.strip()]
        return all(
            is_valid_korean_result(
                orig_lines[idx] if idx < len(orig_lines) else orig_str,
                re.sub(r"^(?:[-―—•·]+\s*)+", "", rl).strip(),
                dict_map,
            )
            for idx, rl in enumerate(res_lines)
        )

    if _has_non_korean_unicode_script(res_str):
        return False
    if RE_CJK_PUNCT.search(res_str) or '""' in res_str or "''" in res_str:
        return False
    if RE_MIXED_GIBBERISH.search(res_str):
        return False
    if is_ai_meta_response(original, res_str):
        return False
    if RE_URL.match(orig_str):
        return True
    if dict_map and orig_str in dict_map and res_str == dict_map[orig_str]:
        return True

    if not _has_any_unicode_letter(orig_str):
        return True

    res_check = _strip_allowed_dict_latin(res_str, dict_map)
    # Strip short uppercase acronyms (e.g., CIA, DNA, FBI, VIP, DJ, IA, TX, TV, PC, AI, GFOR)
    res_check_no_acronyms = re.sub(r'\b[A-Z0-9]{2,5}(?=[\s\.,?!:;\"\'\)\]\-]|$|[가-힣])', ' ', res_check)
    ko_chars = len(RE_KOREAN.findall(res_str))
    latin_chars = len(RE_LATIN_CHAR.findall(res_check_no_acronyms))
    latin_words = RE_LATIN_WORD.findall(res_check_no_acronyms)

    # If the entire line consists of dictionary-approved proper nouns + punctuation, accept it
    if dict_map and res_check != res_str and latin_chars == 0 and ko_chars == 0 and not RE_ACCENTED_LATIN.search(res_check):
        return True

    # Must contain Korean Hangul when the original contained any linguistic letters
    if ko_chars == 0:
        return False

    # Reject severely mutilated 1-2 syllable fragments when the original was a full sentence (>= 15 chars)
    if len(orig_str) >= 15 and ko_chars <= 2:
        return False

    # Reject untranslated or half-translated Latin/European clauses mixed into output
    if latin_words:
        if len(latin_words) >= 2 and latin_chars >= ko_chars:
            return False
        if latin_chars > max(4, int(ko_chars * 1.2)):
            return False

    return True

def clean_json_response(content: str) -> str:
    """Removes markdown code fences and isolates valid JSON string."""
    if not content:
        return ""
    content = content.strip()
    match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', content)
    if match and match.group(1).strip():
        content = match.group(1).strip()
        
    first_bracket = content.find('[')
    first_brace = content.find('{')
    
    if first_bracket != -1 and (first_brace == -1 or first_bracket < first_brace):
        last_bracket = content.rfind(']')
        if last_bracket != -1 and last_bracket > first_bracket:
            return content[first_bracket:last_bracket+1]
    elif first_brace != -1:
        last_brace = content.rfind('}')
        if last_brace != -1 and last_brace > first_brace:
            return content[first_brace:last_brace+1]
            
    return content

def extract_translations_from_parsed(parsed: Any) -> Dict[int, str]:
    """Robustly extracts {id: text} mappings from various JSON formats."""
    result_map: Dict[int, str] = {}
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                iid = item.get("id") if item.get("id") is not None else item.get("index")
                txt = item.get("text") or item.get("korean") or item.get("translation") or item.get("refined_text") or ""
                if iid is not None and str(txt).strip():
                    try:
                        result_map[int(iid)] = str(txt).strip()
                    except (ValueError, TypeError):
                        pass
    elif isinstance(parsed, dict):
        for key in ["subtitles", "items", "translations", "results", "data", "segments"]:
            if key in parsed and isinstance(parsed[key], list):
                return extract_translations_from_parsed(parsed[key])
        
        for val in parsed.values():
            if isinstance(val, list):
                res = extract_translations_from_parsed(val)
                if res:
                    return res

        if ("id" in parsed or "index" in parsed) and ("text" in parsed or "korean" in parsed or "translation" in parsed or "refined_text" in parsed):
            iid = parsed.get("id") if parsed.get("id") is not None else parsed.get("index")
            txt = parsed.get("text") or parsed.get("korean") or parsed.get("translation") or parsed.get("refined_text") or ""
            if iid is not None and str(txt).strip():
                try:
                    result_map[int(iid)] = str(txt).strip()
                except (ValueError, TypeError):
                    pass
            return result_map

        for k, v in parsed.items():
            if str(k).isdigit() and isinstance(v, (str, dict)):
                if isinstance(v, dict):
                    txt = v.get("text") or v.get("korean") or v.get("translation") or v.get("refined_text") or ""
                else:
                    txt = str(v)
                if txt.strip():
                    try:
                        result_map[int(k)] = txt.strip()
                    except (ValueError, TypeError):
                        pass
    return result_map

def extract_subtitles_via_regex(raw_text: str) -> Dict[int, str]:
    """Fallback regex extractor for truncated or malformed JSON responses."""
    results: Dict[int, str] = {}
    pattern = r'\{\s*"id"\s*:\s*(\d+)\s*,\s*"(?:text|korean|translation|refined_text)"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"\s*\}'
    for m in re.finditer(pattern, raw_text):
        try:
            iid = int(m.group(1))
            val = m.group(2).replace('\\"', '"').replace('\\n', ' ').strip()
            if val:
                results[iid] = val
        except Exception:
            pass
    if not results:
        pattern2 = r'"(\d+)"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"'
        for m in re.finditer(pattern2, raw_text):
            try:
                iid = int(m.group(1))
                val = m.group(2).replace('\\"', '"').replace('\\n', ' ').strip()
                if val:
                    results[iid] = val
            except Exception:
                pass
    return results

def _extract_single_json_text(content: str) -> str:
    """Extracts the subtitle string from a single-segment LLM response (JSON object, nested subtitles array, or plain text)."""
    if not content:
        return ""
    cleaned = clean_json_response(content)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            direct = (
                parsed.get("text")
                or parsed.get("korean")
                or parsed.get("translation")
                or parsed.get("refined_text")
            )
            if direct and str(direct).strip():
                return str(direct).strip()
        extracted_map = extract_translations_from_parsed(parsed)
        if extracted_map:
            first_val = next(iter(extracted_map.values()), "")
            if first_val and str(first_val).strip():
                return str(first_val).strip()
    except Exception:
        pass

    regex_map = extract_subtitles_via_regex(content)
    if regex_map:
        first_val = next(iter(regex_map.values()), "")
        if first_val and str(first_val).strip():
            return str(first_val).strip()

    m_text = re.search(r'"(?:text|korean|translation|refined_text)"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', content)
    if m_text and m_text.group(1).strip():
        return m_text.group(1).replace('\\"', '"').replace('\\n', ' ').strip()

    raw_plain = re.sub(r'^```(?:json)?|```$', '', str(content).strip()).strip()
    return raw_plain.strip(' "\'“”‘’')


def _direct_plain_korean_translate(
    raw_text: str,
    dict_map: Optional[Dict[str, str]] = None,
    context_hint: str = "",
) -> Optional[str]:
    """
    Plain-text (non-JSON) single-line Korean translation fallback.
    Avoids JSON schema formatting failures and translates short/idiomatic/proper-noun lines reliably.
    """
    raw_clean = str(raw_text or "").strip()
    if not raw_clean:
        return None
    dict_map = dict_map or {}
    dict_section = build_refiner_dict_section([{"text": raw_clean}], dict_map)
    ctx_block = f"\n[주변 대사 맥락 (말투 참고용)]\n{context_hint}" if context_hint else ""
    try:
        resp = chat_completion(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "당신은 영화·드라마·애니메이션 자막 전문 시니어 한국어 번역가입니다. "
                        "입력된 외국어(영어·일본어·중국어·유럽어 등) 대사를 기계적 직역이나 딱딱한 번역투 없이, "
                        "실제 한국인이 일상에서 대화하듯 자연스럽고 매끄러운 한국어(한글) 구어체 자막 한 줄로만 번역해 출력하세요. "
                        "부연 설명, 따옴표, JSON 기호, 한자, 일본어 가나, 영문 알파벳을 절대 출력하지 마세요. "
                        "인명·고유명사(예: Becca->베카, Harvey Dent->하비 덴트, 春菜->하루나, 冴羽->사에바)는 원어 발음대로 한글 표기하고, "
                        "관용구·구어 표현(예: What brings you here?->여긴 어쩐 일이야?, It doesn't make sense->말도 안 되는 소리야, "
                        "你算什么东西->네까짓 게 뭔데, 気に入らねえ->마음에 안 들어, 切り札->비장의 카드)을 자연스럽게 의역하세요."
                        f"{dict_section}{ctx_block}"
                    ),
                },
                {"role": "user", "content": "Come on, you want me to cut my hand off or what?"},
                {"role": "assistant", "content": "이봐, 내 손을 자르라는 거야 뭐야?"},
                {"role": "user", "content": "What brings you here? Don't get me wrong, I got your back."},
                {"role": "assistant", "content": "여긴 어쩐 일이야? 오해하진 마, 내가 뒤를 봐줄게."},
                {"role": "user", "content": "怎么回事？你别往心里去。"},
                {"role": "assistant", "content": "어떻게 된 일이야? 마음에 담아두지 마."},
                {"role": "user", "content": "気に入らねえんだよ"},
                {"role": "assistant", "content": "마음에 안 든다고"},
                {"role": "user", "content": "今日は春菜のおっぱいをいっぱいお貸してほしいの"},
                {"role": "assistant", "content": "오늘은 하루나의 가슴을 마음껏 빌려줬으면 해"},
                {"role": "user", "content": raw_clean},
            ],
            temperature=0.25,
            format_json=False,
            max_tokens=160,
            timeout=30.0,
            max_retries=2,
        )
        cand = _extract_single_json_text(resp) if ("{" in str(resp) and "}" in str(resp)) else str(resp or "").strip()
        cand = normalize_cjk_punctuation(cand).splitlines()[0].strip(' "\'“”‘’')
        if dict_map and cand:
            cand = apply_dictionary_postprocess(raw_clean, cand, dict_map)
        if cand and not is_ellipsis_only(cand):
            sanitized = sanitize_subtitle_text(raw_clean, cand)
            if sanitized and not is_ellipsis_only(sanitized) and is_valid_korean_result(raw_clean, sanitized, dict_map):
                return sanitized
            if RE_KOREAN.search(cand) and not _has_non_korean_unicode_script(cand):
                return cand
    except Exception as e:
        logger.debug(f"Direct plain Korean translation failed: {e}")
    return None


def _batch_plain_korean_translate(
    batch_segments: List[Dict[str, Any]],
    dict_map: Optional[Dict[str, str]] = None,
    source_lang_hint: str = "외국어",
) -> Dict[int, str]:
    """
    Fast plain-text batch translation for repairing '...' segments without GBNF JSON overhead.
    Uses '[ID] Text' line format and falls back to _direct_plain_korean_translate for any missed line.
    """
    dict_map = dict_map or {}
    out_map: Dict[int, str] = {}
    llm_needed: List[Dict[str, Any]] = []

    for seg in batch_segments:
        sid = seg.get("index")
        raw_clean = str(seg.get("raw_text") or "").strip()
        if sid is None or not raw_clean:
            continue
        fh = fast_translate_short(raw_clean) or transliterate_kana_to_hangul(raw_clean)
        if fh and not is_ellipsis_only(fh):
            if dict_map:
                fh = apply_dictionary_postprocess(raw_clean, fh, dict_map)
            out_map[sid] = fh
        else:
            llm_needed.append(seg)

    if not llm_needed:
        return out_map

    if len(llm_needed) == 1:
        only = llm_needed[0]
        sid = only["index"]
        raw_clean = str(only.get("raw_text") or "").strip()
        res = _direct_plain_korean_translate(raw_clean, dict_map) or refine_single_segment_fallback(
            None, sid, raw_clean, dict_map, source_lang_hint
        )
        if res and not is_ellipsis_only(res):
            out_map[sid] = res
        return out_map

    dict_section = build_refiner_dict_section(llm_needed, dict_map)
    numbered_lines = "\n".join(
        f"[{s['index']}] {str(s.get('raw_text') or '').replace(chr(10), ' ').strip()}"
        for s in llm_needed
    )
    try:
        resp = chat_completion(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "당신은 영화·드라마·애니메이션 자막 전문 시니어 한국어 번역가입니다. "
                        f"입력된 각 '[번호] {source_lang_hint} 대사'를 기계적 직역투 없이 실제 한국인이 일상에서 대화하듯 자연스럽고 생생한 한국어(한글) 구어체 자막으로 번역해 "
                        "반드시 동일한 '[번호] 한국어 자막' 형식으로 한 줄에 하나씩 출력하세요. "
                        "인명과 고유명사는 반드시 원어 발음대로 한글 음차 표기하고, 설명이나 빈 줄은 추가하지 마세요."
                        f"{dict_section}"
                    ),
                },
                {
                    "role": "user",
                    "content": "[1] Come on, you want me to cut my hand off or what?\n[2] Don't get me wrong, it doesn't make any sense.\n[3] 気に入らねえんだよ",
                },
                {
                    "role": "assistant",
                    "content": "[1] 이봐, 내 손을 자르라는 거야 뭐야?\n[2] 오해하지 마, 그건 말도 안 되는 소리잖아.\n[3] 마음에 안 든다고",
                },
                {"role": "user", "content": numbered_lines},
            ],
            temperature=0.2,
            format_json=False,
            max_tokens=1024,
            timeout=50.0,
            max_retries=2,
        )
        raw_by_id = {s["index"]: str(s.get("raw_text") or "").strip() for s in llm_needed}
        for line in str(resp or "").splitlines():
            m = re.match(r"^\s*\[?(\d+)[\]\.\:\)]\s*(.+)$", line.strip())
            if not m:
                continue
            sid = int(m.group(1))
            if sid not in raw_by_id:
                continue
            cand = normalize_cjk_punctuation(m.group(2).strip()).strip(' "\'“”‘’')
            raw_orig = raw_by_id[sid]
            if dict_map and cand:
                cand = apply_dictionary_postprocess(raw_orig, cand, dict_map)
            san = sanitize_subtitle_text(raw_orig, cand)
            if san and not is_ellipsis_only(san) and is_valid_korean_result(raw_orig, san, dict_map):
                out_map[sid] = san
            elif cand and RE_KOREAN.search(cand) and not _has_non_korean_unicode_script(cand) and not is_ellipsis_only(cand):
                out_map[sid] = cand
    except Exception as e:
        logger.debug(f"Plain batch translation failed: {e}")

    for seg in llm_needed:
        sid = seg["index"]
        if sid not in out_map or is_ellipsis_only(out_map[sid]):
            raw_clean = str(seg.get("raw_text") or "").strip()
            fb = _direct_plain_korean_translate(raw_clean, dict_map) or refine_single_segment_fallback(
                None, sid, raw_clean, dict_map, source_lang_hint
            )
            if fb and not is_ellipsis_only(fb):
                out_map[sid] = fb

    return out_map


def _pivot_translate_via_english(raw_text: str) -> Optional[str]:
    """
    Two-step pivot translation: foreign text -> English -> Korean.
    Used as a last-resort fallback when direct JP->KO translation fails.
    Returns pure Korean translation or None if the pivot fails.
    """
    raw_clean = str(raw_text or "").strip()
    if not raw_clean:
        return None
    # Step 1: Translate to English
    try:
        en_response = chat_completion(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a professional subtitle translator. "
                        "Translate the given dialogue into natural spoken English in ONE concise line. "
                        "Output ONLY the English translation with no notes or explanations."
                    ),
                },
                {"role": "user", "content": raw_clean},
            ],
            temperature=0.15,
            format_json=False,
            max_tokens=128,
            timeout=25.0,
            max_retries=1,
        )
        en_text = normalize_cjk_punctuation(str(en_response).strip())
        if not en_text:
            return None
        # Step 2: Translate English to Korean with Korean prompt + few-shot
        ko_response = chat_completion(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "당신은 영어 대화를 자연스러운 한국어 구어체 자막으로 번역하는 전문 번역가입니다. "
                        "설명이 없이 오직 순수 한국어 한글 번역문 한 줄만 출력하세요."
                    ),
                },
                {"role": "user", "content": "Hello? Are you there?"},
                {"role": "assistant", "content": "여보세요? 거기 계세요?"},
                {"role": "user", "content": "Wait a second, I am coming right now."},
                {"role": "assistant", "content": "잠깐만 기다려, 지금 바로 갈게."},
                {"role": "user", "content": "He just hung up on me, how rude!"},
                {"role": "assistant", "content": "그놈 전화를 끊어버리다니, 정말 무례하네!"},
                {"role": "user", "content": en_text},
            ],
            temperature=0.15,
            format_json=False,
            max_tokens=128,
            timeout=25.0,
            max_retries=1,
        )
        ko_text = normalize_cjk_punctuation(str(ko_response).strip())
        if ko_text and is_valid_korean_result(raw_clean, ko_text, {}):
            return ko_text
    except Exception as e:
        logger.debug(f"Pivot translation via English failed: {e}")
    return None


def refine_single_segment_fallback(
    client: Optional[ollama.Client],
    seg_id: int,
    raw_text: str,
    dict_map: Optional[Dict[str, str]] = None,
    source_lang_hint: str = "외국어",
    prior_bad_output: str = "",
    context_hint: str = "",
) -> str:
    """
    Ultra-reliable single-line translation/refinement fallback with Senior persona,
    surrounding dialogue context, dictionary lookup, and multi-turn self-correction.
    """
    if not raw_text or not str(raw_text).strip():
        return "..."
    raw_clean = str(raw_text).strip()
    fast_hit = fast_translate_short(raw_clean)
    if fast_hit:
        if dict_map:
            fast_hit = apply_dictionary_postprocess(raw_clean, fast_hit, dict_map)
        return fast_hit

    dict_map = dict_map or {}
    dict_section = build_refiner_dict_section([{"text": raw_clean}], dict_map)
    ctx_block = f"\n[주변 대사 맥락 (말투·상황 참고용)]\n{context_hint}" if context_hint else ""
    system_prompt = (
        "당신은 20년 차 이상의 경력을 가진 베테랑 외국어(일본어·영어·중국어) 전문 시니어 영상 번역가입니다. "
        f"원문 언어({source_lang_hint})로 된 입력 자막을 기계적 직역 없이 실제 한국인이 대화하듯 자연스럽고 생생한 100% 순수 한국어(한글) 구어체 한 문장으로 번역하세요. "
        '반드시 {"text": "한국어 자막"} 형식의 JSON으로만 응답하세요. '
        "중국어(한자/간체자/번체자), 일본어(히라가나/가타카나), 영어 알파벳을 출력에 단 한 글자도 남기지 마세요. "
        "일본어 인명(예: 春菜->하루나, 夢->유메, 遥香->하루카)은 일본어 발음대로 한글 표기하고, "
        "관용구·일상 표현(예: 気に入らねえんだよ->마음에 안 든다고, 切り札->비장의 카드, おっぱい->가슴)은 자연스러운 한국어 구어체로 의역하세요. "
        f"{dict_section}{ctx_block}\n"
        '예시: 입력 {"id": 1, "text": "夢ちゃんと遥香さんは?"} -> 출력 {"text": "유메랑 하루카 씨는?"}'
    )
    user_prompt = json.dumps({"id": seg_id, "text": raw_clean}, ensure_ascii=False)

    last_bad = str(prior_bad_output or "").strip()
    temperatures = (0.2, 0.3)
    for attempt in range(2):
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
                        f"오류: 직전 응답 '{last_bad[:80]}'에 중국어(한자)·일본어(가나)·외국어가 섞여 있거나 올바른 한국어가 아닙니다. "
                        "한자와 가나를 절대 한 글자도 쓰지 말고, 오직 자연스러운 한국어 한글(가-힣) 구어체로만 다시 번역해 "
                        '{"text": "순수 한글 번역"} JSON으로 응답하세요.'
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
            sanitized = sanitize_subtitle_text(raw_clean, raw_candidate)
            if dict_map:
                sanitized = apply_dictionary_postprocess(raw_clean, sanitized, dict_map)
            if sanitized and is_valid_korean_result(raw_clean, sanitized, dict_map):
                return sanitized
            if raw_candidate:
                last_bad = raw_candidate
        except Exception as e:
            logger.warning(f"Single segment refinement failed for #{seg_id} (attempt {attempt + 1}): {e}")

    # Next: Direct plain-text Korean translation (no JSON schema friction, natural spoken Korean)
    plain_ko = _direct_plain_korean_translate(raw_clean, dict_map, context_hint=context_hint)
    if plain_ko and not is_ellipsis_only(plain_ko):
        return plain_ko

    # Try fast dictionary / short Katakana name transliteration
    fb = fast_translate_short(raw_clean) or transliterate_kana_to_hangul(raw_clean)
    if fb and (not is_ellipsis_only(fb) or not _has_any_unicode_letter(raw_clean)):
        if dict_map:
            fb = apply_dictionary_postprocess(raw_clean, fb, dict_map)
        return fb

    # Last resort: two-step pivot translation (foreign -> English -> Korean)
    pivot = _pivot_translate_via_english(raw_clean)
    if pivot and not is_ellipsis_only(pivot):
        if dict_map:
            pivot = apply_dictionary_postprocess(raw_clean, pivot, dict_map)
        return pivot

    return "..." if not _has_any_unicode_letter(raw_clean) else (fb or raw_clean)


def refine_subtitles_batch(
    client: Optional[ollama.Client],
    batch_segments: List[Dict[str, Any]],
    dict_map: Optional[Dict[str, str]] = None,
    source_lang_hint: str = "외국어",
    prev_context: Optional[List[Dict[str, Any]]] = None,
) -> Dict[int, str]:
    """Refines a single batch of segments via unified LLM router with Senior persona, dialogue context, and dictionary injection."""
    input_payload = [{"id": s["index"], "text": s["raw_text"]} for s in batch_segments]
    dict_map = dict_map or {}
    dict_section = build_refiner_dict_section(batch_segments, dict_map)

    context_section = ""
    if prev_context:
        ctx_lines = [
            f"- [{c.get('index')}] 원문: {c.get('raw_text', '')} -> 한국어: {c.get('refined_text', '')}"
            for c in prev_context[-3:]
            if c.get("refined_text")
        ]
        if ctx_lines:
            context_section = (
                "\n[직전 대사 맥락 (화자 말투·반말/존댓말 일관성 참고용 — 출력 JSON에는 절대 포함하지 마세요)]\n"
                + "\n".join(ctx_lines)
                + "\n"
            )

    full_system = SYSTEM_PROMPT + (dict_section if dict_section else "")
    if source_lang_hint == "한국어":
        user_prompt = (
            f"{context_section}"
            "다음 자막 세그먼트들을 자연스럽고 유창한 한국어 구어체로 교정하고, "
            "외국어(영어/일본어/중국어 등)가 포함된 경우 예외 없이 순수 한국어(한글)로 번역해 주세요 "
            "(출력에 한자·중국어·일본어 절대 금지):\n"
            f"{json.dumps(input_payload, ensure_ascii=False, indent=2)}"
        )
    else:
        user_prompt = (
            f"원문 감지 언어: [{source_lang_hint}]{context_section}\n"
            "아래 자막 세그먼트들을 기계적 직역 없이 앞뒤 대사 흐름과 화자 말투(반말/존댓말)가 자연스럽게 이어지도록 "
            "100% 순수 한국어(한글) 일상 구어체 자막 JSON으로 번역해 주세요 "
            "(출력에 중국어 한자·일본어 가나·영문 알파벳 절대 금지):\n"
            f"{json.dumps(input_payload, ensure_ascii=False, indent=2)}"
        )

    try:
        response_text = chat_completion(
            messages=[
                {"role": "system", "content": full_system},
                {"role": "user", "content": user_prompt}
            ],
            temperature=0.25,
            format_json=True,
            max_tokens=1800,
            timeout=75.0
        )
    except Exception as e:
        logger.warning(f"Batch refinement chat completion failed: {e}. Falling back to single-segment processing.")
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
                logger.warning(f"Could not parse LLM JSON batch: {e}. Attempting regex fallback.")
                result_map = extract_subtitles_via_regex(response_text)

    # Validate & sanitize results: if invalid or untranslated/meta-response, retry individually with surrounding context
    for idx_in_b, seg in enumerate(batch_segments):
        sid = seg["index"]
        raw = seg.get("raw_text", "")
        raw_cand = result_map.get(sid, "")
        # Build local 2-line context hint for single-segment retry so tone/pronouns stay coherent
        neighbor_lines = []
        if idx_in_b > 0:
            prev_s = batch_segments[idx_in_b - 1]
            prev_ko = result_map.get(prev_s["index"], "")
            neighbor_lines.append(f"이전 대사: {prev_s.get('raw_text', '')}" + (f" -> {prev_ko}" if prev_ko else ""))
        if idx_in_b + 1 < len(batch_segments):
            next_s = batch_segments[idx_in_b + 1]
            neighbor_lines.append(f"다음 대사: {next_s.get('raw_text', '')}")
        local_ctx = "\n".join(neighbor_lines)

        if raw_cand:
            trans = sanitize_subtitle_text(raw, raw_cand)
            if dict_map:
                trans = apply_dictionary_postprocess(raw, trans, dict_map)
            if is_valid_korean_result(raw, trans, dict_map):
                result_map[sid] = trans
            else:
                logger.debug(f"Segment #{sid} batch output rejected ('{raw_cand}'). Retrying individually with Korean enforcement.")
                recovered = refine_single_segment_fallback(
                    client, sid, raw, dict_map, source_lang_hint, prior_bad_output=raw_cand, context_hint=local_ctx
                )
                result_map[sid] = recovered
                if not is_valid_korean_result(raw, recovered, dict_map):
                    logger.warning(f"Segment #{sid} could not be fully translated to Korean ('{raw}') -> fallback '{recovered}'")
        else:
            result_map[sid] = refine_single_segment_fallback(
                client, sid, raw, dict_map, source_lang_hint, context_hint=local_ctx
            )

    return result_map

def filter_clean_checkpoint(
    checkpoint: Dict[int, str],
    segments_by_id: Dict[int, Dict[str, Any]],
    dict_map: Optional[Dict[str, str]] = None
) -> Dict[int, str]:
    """Sanitizes and removes any cached items that are untranslated foreign text, '...' placeholders, or AI meta-responses."""
    clean: Dict[int, str] = {}
    for sid, val in checkpoint.items():
        orig_seg = segments_by_id.get(sid)
        orig_raw = orig_seg.get("raw_text", "") if orig_seg else ""
        if _has_any_unicode_letter(orig_raw) and is_ellipsis_only(val):
            logger.info(f"Purging ellipsis placeholder cached item #{sid} (raw='{orig_raw}')")
            continue
        sanitized = sanitize_subtitle_text(orig_raw, val)
        if dict_map and sanitized:
            sanitized = apply_dictionary_postprocess(orig_raw, sanitized, dict_map)
        if not (_has_any_unicode_letter(orig_raw) and is_ellipsis_only(sanitized)) and is_valid_korean_result(orig_raw, sanitized, dict_map):
            clean[sid] = sanitized
        else:
            logger.info(f"Purging invalid/untranslated cached item #{sid}: '{val}'")
    return clean

def refine_subtitles_with_llm(
    segments: List[Dict[str, Any]], 
    batch_size: Optional[int] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    checkpoint_callback: Optional[Callable[[Dict[int, str]], None]] = None,
    initial_checkpoint: Optional[Dict[int, str]] = None,
    checkpoint_path: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """
    Refines all subtitle segments using unified LLM (Ollama or Cloud GPT/Claude/Gemini) in batches.
    Maintains a database/disk checkpoint for crash recovery and instant resume.
    Ensures 100% Korean translation with zero untranslated foreign lines and dictionary accuracy.
    """
    if not segments:
        return segments

    if not batch_size:
        batch_size = get_llm_batch_size()

    source_lang_hint = detect_batch_source_language(segments)
    logger.info(f"Detected dominant STT source language for Korean translation/refinement: {source_lang_hint}")

    # Requirement 1: If 1st-pass STT subtitles are already Korean, skip LLM refinement and generate subtitles directly
    # while filtering out any isolated foreign-script noise hallucinations (e.g. intro Japanese/Chinese STT noise)
    if source_lang_hint == "한국어":
        logger.info("1차 추출된 자막이 한국어(ko)로 감지되어 외국어 노이즈 세그먼트만 제거한 뒤 LLM 정제 없이 즉시 자막으로 생성합니다.")
        try:
            dict_map = get_all_dictionary_map()
        except Exception:
            dict_map = {}
        clean_ko_segments: List[Dict[str, Any]] = []
        for seg in segments:
            raw_val = (seg.get("raw_text") or seg.get("refined_text") or seg.get("text") or "").strip()
            has_ko = bool(RE_KOREAN.search(raw_val))
            has_foreign_script = _has_non_korean_unicode_script(raw_val)
            # Filter out isolated Japanese/Chinese noise hallucination lines that contain zero Hangul
            if not has_ko and has_foreign_script:
                logger.info(f"Filtered out foreign STT hallucination segment #{seg.get('index')} in Korean video: '{raw_val}'")
                continue
            if has_ko and has_foreign_script:
                raw_val = re.sub(r"\s+", " ", _strip_non_korean_unicode_letters(raw_val)).strip()
            if dict_map and raw_val:
                raw_val = apply_dictionary_postprocess(raw_val, raw_val, dict_map)
            seg["raw_text"] = raw_val
            seg["refined_text"] = raw_val
            clean_ko_segments.append(seg)
        if clean_ko_segments:
            for new_idx, seg in enumerate(clean_ko_segments, start=1):
                seg["index"] = new_idx
            segments[:] = clean_ko_segments
        if progress_callback:
            try:
                progress_callback(1, 1)
            except Exception:
                pass
        return segments

    provider = get_active_llm_provider()
    client = None
    if provider == "ollama":
        try:
            client = ollama.Client(host=OLLAMA_HOST, timeout=120.0)
            client.list()
            active_model = resolve_active_ollama_model(client)
            logger.info(f"Connected to Ollama host: {OLLAMA_HOST}, active model: {active_model}")
        except Exception as e:
            if source_lang_hint != "한국어":
                raise RuntimeError(
                    f"Ollama 서비스({OLLAMA_HOST})에 연결할 수 없어 '{source_lang_hint}' STT 자막을 한국어로 번역할 수 없습니다. "
                    f"Ollama 실행 상태를 확인하거나 관리자 설정에서 클라우드 LLM을 선택해 주세요. ({e})"
                )
            logger.warning(f"Could not connect to Ollama service at {OLLAMA_HOST} ({e}). Skipping LLM refinement for Korean STT.")
            return segments
    else:
        settings = get_runtime_settings()
        active_model = settings.get(f"{provider}_model") or provider
        logger.info(f"Refining subtitles using Cloud LLM Provider: [{provider}], model: [{active_model}]")

    # Load Proper Noun Dictionary
    try:
        dict_map = get_all_dictionary_map()
    except Exception as e:
        logger.warning(f"Could not load dictionary map: {e}")
        dict_map = {}

    segments_by_id = {s["index"]: s for s in segments}

    # Load initial checkpoint from parameter or disk fallback
    checkpoint_map: Dict[int, str] = {}
    if initial_checkpoint:
        checkpoint_map = filter_clean_checkpoint(dict(initial_checkpoint), segments_by_id, dict_map)
        logger.info(f"Loaded {len(checkpoint_map)} clean refined segments from database checkpoint.")
    elif checkpoint_path and checkpoint_path.exists():
        try:
            with open(checkpoint_path, "r", encoding="utf-8") as f:
                raw_data = json.load(f)
                loaded = {int(k): v for k, v in raw_data.items()}
                checkpoint_map = filter_clean_checkpoint(loaded, segments_by_id, dict_map)
            logger.info(f"Loaded {len(checkpoint_map)} clean refined segments from checkpoint file {checkpoint_path}")
        except Exception as e:
            logger.warning(f"Failed to load checkpoint file: {e}")

    total_segments = len(segments)
    total_batches = (total_segments + batch_size - 1) // batch_size
    logger.info(f"Refining {total_segments} segments with {active_model} in {total_batches} batches (batch_size={batch_size})...")

    # Process in batches
    for i in range(0, total_segments, batch_size):
        batch = segments[i:i + batch_size]
        current_batch_num = (i // batch_size) + 1

        # Check if all or some segments in this batch are already refined in valid checkpoint
        uncached_batch = [seg for seg in batch if seg["index"] not in checkpoint_map]
        if not uncached_batch:
            for seg in batch:
                seg["refined_text"] = checkpoint_map[seg["index"]]
            if progress_callback:
                progress_callback(current_batch_num, total_batches)
            continue

        try:
            for seg in batch:
                if seg["index"] in checkpoint_map:
                    seg["refined_text"] = checkpoint_map[seg["index"]]

            prev_ctx = segments[max(0, i - 3):i]
            if len(uncached_batch) == 1:
                only_seg = uncached_batch[0]
                only_id = only_seg["index"]
                only_raw = only_seg.get("raw_text", "")
                ctx_lines = [
                    f"이전 대사: {c.get('raw_text', '')} -> {c.get('refined_text', '')}"
                    for c in prev_ctx[-2:]
                    if c.get("refined_text")
                ]
                fb = refine_single_segment_fallback(
                    client, only_id, only_raw, dict_map, source_lang_hint, context_hint="\n".join(ctx_lines)
                )
                refined_map = {only_id: fb}
            else:
                refined_map = refine_subtitles_batch(
                    client, uncached_batch, dict_map, source_lang_hint, prev_context=prev_ctx
                )

            for seg in uncached_batch:
                seg_id = seg["index"]
                raw_txt = seg.get("raw_text", "")
                if seg_id in refined_map and refined_map[seg_id] and not (_has_any_unicode_letter(raw_txt) and is_ellipsis_only(refined_map[seg_id])):
                    val = refined_map[seg_id]
                    seg["refined_text"] = val
                    if is_valid_korean_result(raw_txt, val, dict_map):
                        checkpoint_map[seg_id] = val
                elif seg_id in checkpoint_map and not (_has_any_unicode_letter(raw_txt) and is_ellipsis_only(checkpoint_map[seg_id])):
                    seg["refined_text"] = checkpoint_map[seg_id]
                else:
                    # Single line fallback
                    fb = refine_single_segment_fallback(client, seg_id, raw_txt, dict_map, source_lang_hint)
                    seg["refined_text"] = fb
                    if not (_has_any_unicode_letter(raw_txt) and is_ellipsis_only(fb)) and is_valid_korean_result(raw_txt, fb, dict_map):
                        checkpoint_map[seg_id] = fb

            logger.info(f"Refined batch {current_batch_num}/{total_batches}")

            # Notify checkpoint callback (e.g., PostgreSQL persistence)
            if checkpoint_callback:
                try:
                    checkpoint_callback(checkpoint_map)
                except Exception as cb_err:
                    logger.warning(f"Checkpoint callback failed: {cb_err}")

            # Also save checkpoint to disk file if configured
            if checkpoint_path:
                try:
                    with open(checkpoint_path, "w", encoding="utf-8") as f:
                        json.dump(checkpoint_map, f, ensure_ascii=False, indent=2)
                except Exception as save_err:
                    logger.warning(f"Failed to save disk checkpoint: {save_err}")

            if progress_callback:
                progress_callback(current_batch_num, total_batches)

            # Brief pause to let Windows GPU/display scheduler breathe
            time.sleep(0.05)
        except Exception as e:
            logger.error(f"Error refining batch {current_batch_num}/{total_batches}: {e}. Retrying segments individually...")
            for seg in batch:
                seg_id = seg["index"]
                fb = refine_single_segment_fallback(client, seg_id, seg["raw_text"], dict_map, source_lang_hint)
                seg["refined_text"] = fb
                if is_valid_korean_result(seg["raw_text"], fb, dict_map):
                    checkpoint_map[seg_id] = fb
            if progress_callback:
                progress_callback(current_batch_num, total_batches)

    # Final Verification Pass: Ensure ZERO untranslated foreign segments and dictionary accuracy
    untranslated_count = 0
    for seg in segments:
        raw = seg.get("raw_text", "")
        ref = seg.get("refined_text", "")
        if dict_map and ref:
            ref = apply_dictionary_postprocess(raw, ref, dict_map)
            seg["refined_text"] = ref
        if (_has_any_unicode_letter(raw) and is_ellipsis_only(ref)) or not is_valid_korean_result(raw, ref, dict_map):
            untranslated_count += 1
            fixed = refine_single_segment_fallback(client, seg["index"], raw, dict_map, source_lang_hint)
            seg["refined_text"] = fixed
            if not (_has_any_unicode_letter(raw) and is_ellipsis_only(fixed)) and is_valid_korean_result(raw, fixed, dict_map):
                checkpoint_map[seg["index"]] = fixed

    if untranslated_count > 0:
        logger.info(f"Completed final verification pass: corrected {untranslated_count} remaining segments to Korean.")
        if checkpoint_callback:
            try:
                checkpoint_callback(checkpoint_map)
            except Exception:
                pass
        if checkpoint_path:
            try:
                with open(checkpoint_path, "w", encoding="utf-8") as f:
                    json.dump(checkpoint_map, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

    return segments
