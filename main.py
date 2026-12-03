"""
리멤버 커뮤니티 스팸 감지기 (키워드 + LLM 하이브리드)
─────────────────────────────────────────────────────
1차: 키워드로 명확한 스팸 즉시 감지 (무료, 무제한)
2차: 애매한 글만 Gemini LLM에 전달 (무료 티어 내)
3차: Gemini 실패 시 최대 3회 재시도 후 건너뜀 (눈덩이 방지)
"""

import os
import re
import json
import time
import hashlib
import urllib.request
from html.parser import HTMLParser


# ═══════════════════════════════════════════════
# 설정
# ═══════════════════════════════════════════════
BASE_URL = "https://community.rememberapp.co.kr"
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SEEN_FILE = "seen_posts.json"

GEMINI_MODEL = "gemini-3.8-flash"
MAX_LLM_CALLS_PER_RUN = 30   # 1회 실행당 LLM 호출 상한
MAX_LLM_RETRIES = 3          # 포스트당 최대 LLM 재시도 (실패 시)
MAX_POSTS_PER_RUN = 50        # 1회 실행당 최대 처리 글 수
AUTO_SEED_THRESHOLD = 100     # 새 글이 이보다 많으면 자동 시드


# ═══════════════════════════════════════════════
# 커뮤니티 목록 (관심사 11 + 직무 45 = 56개)
# ═══════════════════════════════════════════════
INTEREST_COMMUNITIES = {
    61: "회사생활",
    80: "이슈토론",
    82: "재테크",
    89: "자유주제",
    91: "술 이야기",
    92: "취미생활",
    93: "이직/커리어",
    109: "서류/면접 팁",
    110: "연애",
    111: "결혼생활",
    116: "자랑거리",
}

JOB_COMMUNITIES = {
    2: "CEO/법인대표",
    5: "재무/회계",
    7: "금융/투자",
    8: "부동산 개발",
    9: "법률전문가",
    10: "인사/HR",
    11: "바이오/헬스케어",
    13: "대학 교수",
    15: "유치원/학교 교사",
    16: "영업/세일즈",
    19: "마케팅",
    20: "IT 직군",
    21: "IT 엔지니어",
    24: "AI/빅데이터",
    26: "R&D",
    29: "건설/건축",
    30: "생산/제조",
    31: "무역/유통/물류",
    32: "커머스/MD",
    33: "공직/공무원",
    34: "방송/언론",
    35: "미디어/문화/예술",
    38: "사회복지사",
    39: "종교인",
    40: "통/번역사",
    44: "고객대응/CS",
    45: "비서",
    47: "정보보안",
    53: "데이터분석",
    55: "ESG/CSR",
    56: "PE/VC",
    59: "자영업",
    60: "전략/기획",
    62: "디자이너",
    65: "은행 근무자",
    66: "식음료/외식 업계",
    76: "단체/협회",
    77: "기업교육/산업강사",
    87: "프리랜서/1인기업",
    90: "기획/PM/PO",
    107: "총무/GA",
    112: "컨설팅",
    113: "홍보/PR",
    114: "설계/엔지니어링",
    115: "의료/보건",
}

ALL_COMMUNITIES = {**INTEREST_COMMUNITIES, **JOB_COMMUNITIES}


# ═══════════════════════════════════════════════
# 1단계: 커뮤니티 페이지에서 글 목록 가져오기
# ═══════════════════════════════════════════════
class PostParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.posts = []
        self._current_href = None
        self._current_text = []
        self._in_post_link = False
        self._in_feed = False

    def handle_starttag(self, tag, attrs):
        if tag == "a" and self._in_feed:
            href = dict(attrs).get("href", "")
            if "/post/" in href:
                self._in_post_link = True
                self._current_href = href
                self._current_text = []

    def handle_endtag(self, tag):
        if tag == "a" and self._in_post_link:
            text = " ".join(self._current_text).strip()
            if self._current_href and text:
                match = re.search(r"/post/(\d+)", self._current_href)
                if match:
                    parsed = self._parse_post_parts(self._current_text, text)
                    parsed["id"] = match.group(1)
                    parsed["url"] = f"{BASE_URL}/post/{match.group(1)}"
                    self.posts.append(parsed)
            self._in_post_link = False

    def handle_data(self, data):
        if "최신글" in data or "새글피드" in data:
            self._in_feed = True
        if self._in_post_link:
            stripped = data.strip()
            if stripped:
                self._current_text.append(stripped)

    @staticmethod
    def _parse_post_parts(parts, full_text):
        title = parts[0] if parts else full_text
        author = ""
        time_str = ""
        views = ""
        likes = ""
        comments = ""
        body = full_text

        meta_re = re.compile(
            r'^(.*?)\s+'
            r'(\S+)\s+'
            r'(방금|\d+분\s*전|\d+시간\s*전|\d+일\s*전|\d{1,2}월\s*\d{1,2}일)'
            r'\s*(?:조회수)*\s*(\d[\d,]*)'
            r'\s*(?:좋아요)*\s*(\d[\d,]*)'
            r'\s*(?:댓글)*\s*(\d[\d,]*)\s*$',
            re.DOTALL
        )
        m = meta_re.match(full_text)
        if m:
            body = m.group(1).strip()
            author = m.group(2)
            time_str = m.group(3)
            views = m.group(4)
            likes = m.group(5)
            comments = m.group(6)

        if body.startswith(title) and len(body) > len(title):
            body = body[len(title):].strip()

        return {
            "title": title,
            "body": body,
            "text": full_text,
            "author": author,
            "time": time_str,
            "views": views,
            "likes": likes,
            "comments": comments,
        }


def fetch_community_posts(community_id: int, community_name: str) -> list:
    url = f"{BASE_URL}/community/{community_id}"
    req = urllib.request.Request(url, headers={"User-Agent": "SpamDetector/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8")
    except Exception as e:
        print(f"    ⚠️ [{community_name}] 페이지 로드 실패: {e}")
        return []

    parser = PostParser()
    parser.feed(html)

    seen = set()
    unique = []
    for p in parser.posts:
        if p["id"] not in seen:
            seen.add(p["id"])
            p["community"] = community_name
            unique.append(p)
    return unique


def fetch_all_posts() -> list:
    all_posts = []
    seen_ids = set()
    for cid, cname in ALL_COMMUNITIES.items():
        posts = fetch_community_posts(cid, cname)
        count = 0
        for p in posts:
            if p["id"] not in seen_ids:
                seen_ids.add(p["id"])
                all_posts.append(p)
                count += 1
        if count > 0:
            print(f"    📥 [{cname}] {count}개")
        time.sleep(0.3)
    return all_posts


# ═══════════════════════════════════════════════
# 2단계: 키워드 기반 스팸 판별 (1차 필터)
# ═══════════════════════════════════════════════
def normalize_text(text: str) -> str:
    """한글 사이 특수문자/공백 제거 (스패머 우회 대응)"""
    normalized = text
    for _ in range(3):
        normalized = re.sub(
            r'([가-힣])\s*[.\·\-_~,;:!?/\\|+\s\'"""'']+\s*([가-힣])',
            r'\1\2',
            normalized,
        )
    return normalized


def _text_hash(title: str) -> str:
    """제목 기반 해시 (메타데이터 변경에 영향 안 받도록)"""
    return hashlib.md5(title.encode("utf-8")).hexdigest()[:12]


# ── 사주/운세 키워드 ──
FORTUNE_KEYWORDS = [
    "운세", "사주", "타로", "신점", "궁합", "점술", "점괘",
    "관상", "손금", "작명", "역학", "명리", "풍수",
    "四柱", "ㅇㅅ", "ㅅㅈ",
    "올해의흐름", "타고난기운", "앞날을봐",
    "연애운", "이성운", "재물운", "이직운", "취업운", "결혼운", "시험운",
    "올해운", "내년운", "금전운",
    "운의흐름", "운흐름", "올해운세", "내년운세",
    "운명", "생년월일", "사주풀이", "운명풀이",
    # 스패머 고의 오타
    "윤세", "운새",
    # 은어
    "운대", "운때", "누가들어올지", "언제들어올지", "나만의때",
    "각자만의흐름", "인연은있는지", "운이들어와", "운이들어올지",
    "생명선", "재물선", "애정선", "두뇌선",
]

# ── 상담 유도 / 홍보 패턴 ──
SOLICITATION_PATTERNS = [
    r"\d+\s*명.{0,10}봐드",
    r"봐\s*[드볼줄줍랴]",
    r"보\s*[ㅏ-ㅣ]\s*드",
    r"풀어\s*[드볼줄줍보봐]",
    r"댓글.{0,15}[주남달]",
    r"댓\s*글",
    r"오픈\s*채팅",
    r"카[카톡].{0,10}링크",
    r"open\.kakao\.com",
    r"chatgpt\.site",
    r"DM\s*주",
    r"무료.{0,10}상담",
    r"상담.{0,10}무료",
    r"신청.{0,10}받",
    r"받.{0,10}신청",
    r"알려\s*드",
    r"상담\s*[해드]",
    r"연락\s*[주줘]",
]

# ── 사주 스팸 전용 서술어 ──
_SPAM_VERB = r"(봐드|풀어드|해석해드|확인해드|파악해드)"

# ── 단독 스팸 패턴 (1개만 걸려도 스팸) ──
_NUM = r"(\d+|한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|한두|두세|세네|네다섯|대여섯|서너)"

STANDALONE_SPAM_PATTERNS = [
    # 사주류: N명 봐드려요
    _NUM + r"\s*(명|분)\s*(만|정도|정두)?\s*" + _SPAM_VERB,
    r"(몇|몇몇)\s*(명|분)(들)?\s*(만)?\s*" + _SPAM_VERB,
    r"(가볍게|간단히|간단하게).{0,15}" + _SPAM_VERB,
    _NUM + r"\s*(명|분).{0,15}신청",
    r"\d+\s*명\s*(만|만요)?\s*$",
    # 사주 도메인/링크
    r"(maeumgyeol|magickimm|chatgpt\.site)",
    # 신세한탄 가장형
    r"(연애|결혼|이직|회사|직장|승진|풀리지\s*않는|안\s*풀리는|답답한)"
    r".{0,60}(운대|운때|나만의\s*때|누가\s*들어올지|언제\s*들어올지|인연은\s*있는지|운.{0,3}흐름|운이\s*들어|앞날을\s*[보봐파]|윤세|운새|앞으로.{0,5}흐름)",
    r"(연애|결혼|이직|회사|직장|승진|풀리지\s*않는|안\s*풀리는|답답한)"
    r".{0,60}흐름.{0,20}" + _SPAM_VERB,
    r"(각자만의|나만의|본인만의).{0,30}(운대|운때|흐름|때가).{0,20}(있는|궁금|없)",
    # ── 설문/서베이 스팸 ──
    r"(설문|서베이|survey).{0,20}(참여|응답|부탁|작성|해주|해 주)",
    r"(참여|응답).{0,15}(설문|서베이|survey|조사)",
    r"(설문|서베이|조사).{0,20}(링크|link|forms\.)",
    r"forms\.gle/",
    r"naver\.me/.{3,}",
    r"typeform\.com",
    r"surveymonkey\.com",
    r"docs\.google\.com/forms",
    # ── 도박/불법 스팸 ──
    r"(카지노|casino|토토|toto|슬롯|slot|바카라|baccarat)",
    r"(대출|대환|월변|일수).{0,10}(가능|상담|신청|문의)",
    # ── 명시적 홍보 자인 ──
    r"(홍보|광고).{0,5}(글|입니다|합니다|드립니다|해요|할게요)",
    # ── 유료 교육/세미나/워크숍 홍보 ──
    r"(교육비|참가비|수강료|수강비|등록비)\s*[:：]?\s*[\d,]+\s*원",
    r"(얼리버드|early\s*bird).{0,30}[\d,]+\s*원",
    r"선착순\s*\d+\s*(명|분|인)",
    r"참가\s*(신청|접수|등록).{0,20}(메일|mail|이메일|전화|연락처|문의)",
    r"(입금|계좌).{0,20}(농협|국민|신한|우리|하나|기업|SC|씨티)",
    # ── 모집/채용 홍보 ──
    r"(모집|채용).{0,15}(합니다|공고|안내|중입니다|중이에요)",
    r"(인재|멤버|팀원|직원)\s*(모집|채용|구합니다|구해요|구함)",
    # ── 참여 요청 / 인터뷰·리서치 모집 ──
    r"(참여|응답).{0,15}(요청|부탁|찾고\s*있|모집|구합)",
    r"(인터뷰|설문|조사|리서치|연구).{0,20}(참여.{0,10}(분|자)|모집|찾고\s*있)",
    r"(사례금|사례비|답례품|리워드|보상).{0,10}(지급|드|제공)",
    r"(연락|문의).{0,5}(주시면|주세요|바랍니다|드리겠).{0,20}(설명|안내|상담|상세)",
    r"관심.{0,10}(있으신|있는).{0,15}(분|자|분들).{0,20}(연락|메일|mail|이메일|DM)",
]

# ── 일반 대화 제외 패턴 ──
EXCLUDE_PATTERNS = [
    r"사주.*받았",
    r"타로.*갔",
]

# ── 외부 링크 패턴 (LLM 2차 판별 대상) ──
EXTERNAL_LINK_PATTERNS = [
    r"https?://",
    r"www\.[a-zA-Z0-9\-]+\.[a-zA-Z]{2,}",
    r"[a-zA-Z0-9\-]+\.(com|net|org|co\.kr|kr|io)\b",
    r"open\.kakao\.com",
    r"bit\.ly/",
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
    r"링크.{0,5}(남겨|올려|걸어|첨부|공유)",
]


def check_spam_keyword(text: str) -> dict:
    """
    키워드 기반 스팸 판별.
    반환값:
      is_spam=True  → 확실한 스팸 (바로 알림)
      is_spam=False, needs_llm=True  → 애매함 (LLM에 넘김)
      is_spam=False, needs_llm=False → 정상 (스킵)
    """
    normalized = normalize_text(text)
    combined = text + " " + normalized

    # 1) 제외 패턴 (일반 대화)
    for pattern in EXCLUDE_PATTERNS:
        if re.search(pattern, combined):
            return {"is_spam": False, "needs_llm": False, "reason": "일반 대화로 판단"}

    # 2) 단독 스팸 패턴 (1개만 걸려도 확정)
    for pattern in STANDALONE_SPAM_PATTERNS:
        if re.search(pattern, combined, re.IGNORECASE):
            return {
                "is_spam": True,
                "needs_llm": False,
                "reason": "키워드: 단독 스팸 패턴 감지",
            }

    # 3) 사주 키워드 + 상담유도 조합
    found_keywords = [kw for kw in FORTUNE_KEYWORDS if kw in combined]
    found_solicitations = [p for p in SOLICITATION_PATTERNS if re.search(p, combined)]

    if found_keywords and found_solicitations:
        kw_str = ", ".join(found_keywords[:3])
        return {
            "is_spam": True,
            "needs_llm": False,
            "reason": f"키워드: [{kw_str}] + 상담유도",
        }

    if len(found_keywords) >= 2:
        kw_str = ", ".join(found_keywords[:3])
        return {
            "is_spam": True,
            "needs_llm": False,
            "reason": f"키워드: 복수 감지 [{kw_str}]",
        }

    # 4) 외부 링크가 있으면 LLM에 넘기기 (홍보/설문 가능성)
    has_link = any(re.search(p, combined, re.IGNORECASE) for p in EXTERNAL_LINK_PATTERNS)
    if has_link:
        return {
            "is_spam": False,
            "needs_llm": True,
            "reason": "외부 링크 포함 → LLM 판별 필요",
        }

    # 5) 사주 키워드 1개 + 상담유도 없음 → LLM에 넘기기
    if found_keywords:
        return {
            "is_spam": False,
            "needs_llm": True,
            "reason": f"키워드 약한 감지 [{found_keywords[0]}] → LLM 판별 필요",
        }

    # 6) 정상
    return {"is_spam": False, "needs_llm": False, "reason": "스팸 패턴 미감지"}


# ═══════════════════════════════════════════════
# 3단계: Gemini LLM 스팸 판별 (2차 필터)
# ═══════════════════════════════════════════════
SPAM_DETECTION_PROMPT = """당신은 프로페셔널 커뮤니티의 스팸 게시글 탐지 전문가입니다.

아래 게시글이 스팸인지 판별해 주세요.

## 스팸 기준
1) 홍보/광고/판매: 제품·서비스·앱·강의·코칭 홍보, 프로모션 링크, 판매 유도
2) 설문조사/리서치: 설문 참여 요청, 응답 부탁, 리서치 대상 모집
3) 가입 유도: 회원 모집, 사전등록, 서비스 가입 유도
4) 사주/운세/점술: 사주·타로·신점·궁합 관련 홍보·상담 유도 (단순 대화 제외)
5) 불법 거래/링크: 도박, 불법 대출, 사기성 링크
6) 구인/구직 홍보: 채용 공고, 인재 모집 (커리어 고민 상담과 구분)

## 스팸이 아닌 것
- 진심 어린 커리어/연애/재테크 고민 상담
- 정보 공유, 질의응답, 일상 대화
- 개인 경험담, 후기
- 뉴스/기사 공유 (홍보 목적 아닌)

## 주의
- 스패머는 단어를 변형합니다 (예: "운. 세", "설 문")
- "몇 명 봐드립니다", "댓글 주시면" 같은 무료 상담 유도 패턴에 주목
- 외부 링크가 있다고 무조건 스팸은 아닙니다 (맥락 판단)

## 응답 형식
반드시 아래 JSON 형식으로만 응답하세요:
{"is_spam": true 또는 false, "reason": "판단 근거 한 줄"}

## 게시글
{post_text}
"""


def check_spam_llm(text: str) -> dict | None:
    """
    Gemini LLM으로 스팸 판별.
    성공 시 {"is_spam": bool, "reason": str} 반환.
    실패 시 None 반환.
    """
    if not GEMINI_API_KEY:
        return None

    prompt = SPAM_DETECTION_PROMPT.replace("{post_text}", text)
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 256},
    }).encode("utf-8")

    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    for attempt in range(2):  # 최대 2회 시도 (429 시 1회 재시도)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            raw = data["candidates"][0]["content"]["parts"][0]["text"]
            raw = re.sub(r"```json\s*|```", "", raw).strip()
            result = json.loads(raw)

            if "is_spam" in result and "reason" in result:
                return result
            print(f"    ⚠️ LLM 응답 형식 오류: {raw[:100]}")
            return None

        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                print(f"    ⏳ 429 에러, 15초 대기 후 재시도...")
                time.sleep(15)
                # 재시도 시 request 객체 재생성 (한번 사용된 건 재사용 불가)
                req = urllib.request.Request(
                    url, data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                continue
            print(f"    ⚠️ LLM 호출 실패: {e}")
            return None

        except Exception as e:
            print(f"    ⚠️ LLM 호출 실패: {e}")
            return None

    return None


# ═══════════════════════════════════════════════
# 4단계: Slack 알림
# ═══════════════════════════════════════════════
def send_slack_alert(post: dict, reason: str, method: str = "키워드"):
    community = post.get("community", "알 수 없음")
    title = post.get("title", "")
    body = post.get("body", "")
    author = post.get("author", "")
    views = post.get("views", "0")
    likes = post.get("likes", "0")
    comments = post.get("comments", "0")

    preview = body[:200] + ("..." if len(body) > 200 else "") if body else "(본문 없음)"

    message = {
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "🚨스팸 감지🚨"},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*커뮤니티 :*  {community}"},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*제목 :*  {title}"},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*내용 :*\n{preview}"},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*작성자 :*  {author}"},
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*조회 | 좋아요 | 댓글수 :*  {views} | {likes} | {comments}",
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*판별 방식 :*  {method}\n*판별 사유 :*  {reason}",
                },
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "🔗 바로가기"},
                        "url": post["url"],
                    }
                ],
            },
        ]
    }

    payload = json.dumps(message).encode("utf-8")
    req = urllib.request.Request(
        SLACK_WEBHOOK_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=10)
    print(f"  ✅ Slack 알림 전송: [{community}] {post['url']}")


# ═══════════════════════════════════════════════
# 데이터 관리 (seen + retries)
# ═══════════════════════════════════════════════
def load_data() -> dict:
    """
    반환 형식: {"seen": {id: hash, ...}, "retries": {id: count, ...}}
    이전 포맷(list 또는 flat dict)에서 자동 마이그레이션.
    """
    if not os.path.exists(SEEN_FILE):
        return {"seen": {}, "retries": {}}

    try:
        with open(SEEN_FILE, "r") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, IOError):
        return {"seen": {}, "retries": {}}

    # 새 형식: {"seen": {...}, "retries": {...}}
    if isinstance(raw, dict) and "seen" in raw:
        return raw

    # 이전 형식: {id: hash} (flat dict)
    if isinstance(raw, dict):
        return {"seen": raw, "retries": {}}

    # 아주 오래된 형식: [id, id, ...] (list)
    if isinstance(raw, list):
        return {"seen": {str(i): "" for i in raw}, "retries": {}}

    return {"seen": {}, "retries": {}}


def save_data(data: dict):
    # seen을 최근 3000개로 제한
    seen = data["seen"]
    if len(seen) > 3000:
        sorted_ids = sorted(seen.keys(), key=lambda x: int(x) if x.isdigit() else 0, reverse=True)
        data["seen"] = {k: seen[k] for k in sorted_ids[:3000]}

    with open(SEEN_FILE, "w") as f:
        json.dump(data, f, ensure_ascii=False)


# ═══════════════════════════════════════════════
# 메인 실행
# ═══════════════════════════════════════════════
def main():
    print("🔍 리멤버 커뮤니티 스팸 감지 시작 (하이브리드)")
    print(f"  📌 검사 대상: {len(ALL_COMMUNITIES)}개 커뮤니티")
    print(f"  📌 검사 방식: 키워드(1차) + Gemini LLM(2차)\n")

    data = load_data()
    seen = data["seen"]
    retries = data["retries"]
    print(f"  📋 기존 확인 글: {len(seen)}개, 재시도 대기: {len(retries)}개\n")

    # ── 시드 모드: 최초 실행 시 모든 글 등록만 ──
    is_seed = len(seen) == 0 and len(retries) == 0

    # ── 글 수집 ──
    all_posts = fetch_all_posts()
    print(f"\n  📊 총 수집: {len(all_posts)}개")

    # ── 새 글 필터링 (해시 기반) ──
    new_posts = []
    for p in all_posts:
        pid = p["id"]
        h = _text_hash(p.get("title", ""))
        if pid in seen and seen[pid] == h:
            continue  # 이미 처리 + 내용 동일
        new_posts.append(p)

    print(f"  🆕 새/변경 글: {len(new_posts)}개")

    # ── 시드 모드 ──
    if is_seed:
        print("\n  🌱 시드 모드: 최초 실행이므로 모든 글을 등록만 합니다.")
        for p in all_posts:
            seen[p["id"]] = _text_hash(p.get("title", ""))
        save_data({"seen": seen, "retries": {}})
        print(f"  ✅ {len(all_posts)}개 글 등록 완료 (검사 없이)")
        return

    # ── 자동 시드: 새 글이 너무 많으면 ──
    if len(new_posts) > AUTO_SEED_THRESHOLD:
        print(f"\n  🌱 자동 시드: 새 글 {len(new_posts)}개 > {AUTO_SEED_THRESHOLD}개")
        print("     → 커뮤니티 추가 등으로 판단, 검사 없이 등록합니다.")
        for p in new_posts:
            seen[p["id"]] = _text_hash(p.get("title", ""))
        save_data({"seen": seen, "retries": retries})
        print(f"  ✅ {len(new_posts)}개 글 등록 완료")
        return

    if not new_posts:
        print("  ℹ️  새 글이 없습니다.")
        save_data({"seen": seen, "retries": retries})
        return

    # ── 처리 상한 ──
    if len(new_posts) > MAX_POSTS_PER_RUN:
        print(f"  ⚠️ 처리 상한 {MAX_POSTS_PER_RUN}개 적용 (나머지는 다음 실행)")
        new_posts = new_posts[:MAX_POSTS_PER_RUN]

    # ── 스팸 검사 시작 ──
    spam_count = 0
    llm_calls = 0
    llm_skipped = 0

    for post in new_posts:
        pid = post["id"]
        title_hash = _text_hash(post.get("title", ""))

        # ── 1차: 키워드 검사 ──
        result = check_spam_keyword(post["text"])

        if result["is_spam"]:
            # 키워드로 확정 스팸
            spam_count += 1
            print(f"\n  🚨 [키워드] [{post.get('community', '')}] {post['text'][:50]}...")
            print(f"     사유: {result['reason']}")
            try:
                send_slack_alert(post, result["reason"], method="키워드")
            except Exception as e:
                print(f"    ⚠️ 슬랙 전송 오류: {e}")
            seen[pid] = title_hash
            retries.pop(pid, None)
            continue

        if not result["needs_llm"]:
            # 정상 글 → 스킵
            seen[pid] = title_hash
            retries.pop(pid, None)
            continue

        # ── 2차: LLM 판별 필요 ──
        retry_count = retries.get(pid, 0)

        # 재시도 횟수 초과 → 포기
        if retry_count >= MAX_LLM_RETRIES:
            print(f"  ⏭️ LLM 재시도 초과 ({MAX_LLM_RETRIES}회), 건너뜀: {post['text'][:40]}...")
            seen[pid] = title_hash
            retries.pop(pid, None)
            llm_skipped += 1
            continue

        # LLM 호출 상한 체크
        if llm_calls >= MAX_LLM_CALLS_PER_RUN:
            print(f"  ⏭️ LLM 호출 상한 도달 ({MAX_LLM_CALLS_PER_RUN}회), 다음 실행으로 미룸")
            # seen에 추가하지 않음 → 다음 실행에서 다시 시도
            continue

        # API 키 없으면 LLM 스킵
        if not GEMINI_API_KEY:
            print("  ⏭️ GEMINI_API_KEY 없음 → LLM 건너뜀")
            seen[pid] = title_hash
            retries.pop(pid, None)
            continue

        # LLM 호출
        print(f"  🤖 LLM 판별 중: {post['text'][:40]}...")
        llm_result = check_spam_llm(post["text"])
        llm_calls += 1

        if llm_result is None:
            # LLM 실패 → 재시도 카운터 증가
            retries[pid] = retry_count + 1
            print(f"    ↩️ 실패 (재시도 {retry_count + 1}/{MAX_LLM_RETRIES})")
            continue

        if llm_result["is_spam"]:
            spam_count += 1
            reason = llm_result["reason"]
            print(f"\n  🚨 [LLM] [{post.get('community', '')}] {post['text'][:50]}...")
            print(f"     사유: {reason}")
            try:
                send_slack_alert(post, reason, method="LLM")
            except Exception as e:
                print(f"    ⚠️ 슬랙 전송 오류: {e}")

        seen[pid] = title_hash
        retries.pop(pid, None)
        time.sleep(4)  # LLM 호출 간 대기 (429 방지)

    # ── 저장 ──
    save_data({"seen": seen, "retries": retries})

    print(f"\n✅ 완료!")
    print(f"  새 글 {len(new_posts)}개 중 스팸 {spam_count}개 감지")
    print(f"  LLM 호출: {llm_calls}회, LLM 포기: {llm_skipped}개")
    print(f"  재시도 대기: {len(retries)}개")


if __name__ == "__main__":
    main()
