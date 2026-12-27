"""Rule based understanding of short customer messages.

Covers English, Hinglish (roman Hindi), Hindi (devanagari) and Tamil. An LLM is only
asked when these rules come back with nothing (see llm.py).
"""
import re
from datetime import date, timedelta

DIGITS = str.maketrans("०१२३४५६७८९௦௧௨௩௪௫௬௭௮௯", "01234567890123456789")

DEVANAGARI = re.compile(r"[\u0900-\u097F]")
TAMIL = re.compile(r"[\u0B80-\u0BFF]")

HINGLISH_WORDS = set("""
kal aaj parso shaam subah dopahar raat nahi nahin haan han hai hain kar karo karna mera meri mere
mujhe aap ap kya kyun kyu bhai bhaiya ji theek thik accha acha bhej bhejo bhejna chahiye chahie
paas ghar pata wala wali se ko ka ki ke mein baje tak abhi baad mat ruko bas
dena lo lena aana aao kab kaise paisa paise wapas samay sahi galat tha thi
""".split())

TA_ROMAN_WORDS = set("""
naalai naalaiku inniku indru illa illai venam venaam sari seri aama enga vandhu nan naan maalai kaalai madhiyam mathiyam
""".split())


def norm(text):
    return (text or "").translate(DIGITS).strip()


def detect_lang(text, fallback="en"):
    """Script wins; for roman text look for hindi / tamil words. Short, ambiguous
    replies ("ok", "yes") keep whatever language the chat was already in."""
    t = norm(text)
    if TAMIL.search(t):
        return "ta"
    if DEVANAGARI.search(t):
        return "hi"
    words = re.findall(r"[a-z]+", t.lower())
    if not words:
        return fallback
    hits = sum(1 for w in words if w in HINGLISH_WORDS)
    if hits >= 2 or (hits == 1 and fallback in ("hinglish", "hi")) or (hits == 1 and len(words) <= 2):
        return "hinglish"
    if any(w in TA_ROMAN_WORDS for w in words):
        return "ta"
    if len(words) >= 4:
        return "en"
    return fallback


def canon_lang(raw):
    """Map whatever the TMS calls a language onto en / hinglish / hi / ta."""
    s = str(raw or "").strip().lower()
    if s in ("hi", "hindi", "hi-in", "hi_in"):
        return "hi"
    if s in ("ta", "tamil", "ta-in", "ta_in"):
        return "ta"
    if s in ("hinglish", "hi-latn", "hi_latn", "hin", "hi-en", "hi_en"):
        return "hinglish"
    return "en"


# ---------------------------------------------------------------- intents

STOP_RE = re.compile(
    # the whole message is basically "stop"
    r"^\W*(please\s+|pls\s+)?(stop|unsubscribe|opt[\s-]?out|dnd)\W*(please|pls|now|it|messages?)?\W*$"
    # "ok stop", "please stop"
    r"|^\W*(\w+\W+){0,2}(stop|unsubscribe)\W*$"
    # explicit asks that mean opt-out ("stop wasting my time" is not one of them)
    r"|^\W*stop\s+(all|every\w*)\s+(messag\w*|msgs?|texts?)\W*$|^\W*stop\s+kar\s+do\W*$"
    r"|(stop|band\s*karo|mat\s*karo)\s+(messag\w*|msg|text\w*|call\w*|send\w*|contact\w*|whatsapp|bhej\w*)"
    r"|(don'?t|do\s+not|dont)\s+(call|message|text|contact|whatsapp|msg)\s+me"
    r"|bhejna\s+band|bhejna\s+bandh|msg\s*mat|message\s*mat|mat\s*bhejo\s*(msg|message)|band\s*karo\s*(msg|message)"
    r"|मैसेज\s*(मत|बंद)|मैसेज\s*बंद\s*करो|संदेश\s*बंद|मत\s*भेजो\s*मैसेज|स्टॉप|भेजना\s*बंद"
    r"|நிறுத்து|நிறுத்துங்கள்|மெசேஜ்\s*அனுப்ப\s*வேண்டாம்",
    re.I,
)

ABUSE_WORDS = [
    "fuck", "fck", "bastard", "bitch", "asshole", "shit", "idiot", "moron", "stupid", "dumb",
    "chutiya", "chutiye", "madarchod", "mc", "bc", "bhosd", "gandu", "harami", "kamina", "kutta",
    "kutte", "saala", "saale", "bewakoof", "pagal", "gadha", "ullu",
    "चूतिया", "मादरचोद", "हरामी", "कमीना", "कुत्ता", "बेवकूफ", "गधा", "गंदू",
    "முட்டாள்", "பைத்தியம்", "நாயே", "கோமாளி", "லூசு", "ஒத்தா", "தேவடியா",
    # plain hostility, which the desk also just ends politely
    "useless", "worthless", "pathetic", "rubbish", "nonsense", "go to hell", "worst company", "scammer", "scammers",
    "bekaar", "bekar", "ghatiya", "bakwas", "dimaag mat khao", "pareshan mat",
    "बेकार", "घटिया", "परेशान मत", "दिमाग मत", "बकवास",
    "பயனற்ற", "தொல்லை", "குப்பை",
    "get lost", "shut up", "bhad mein jao", "chor ho", "fraud company", "you frauds",
]
ABUSE_RE = re.compile(
    r"(?<![a-z])(" + "|".join(re.escape(w) for w in ABUSE_WORDS if w.isascii()) + r")s?(?![a-z])"
    + "|" + "|".join(re.escape(w) for w in ABUSE_WORDS if not w.isascii()),
    re.I,
)

MONEY_ASK_RE = re.compile(
    r"refund|discount|cashback|compensat|\d+\s*%\s*off|percent\s*off|coupon|voucher|free\s*(delivery|shipping)|waive|"
    r"paise\s*wapas|paisa\s*wapas|पैसे\s*वापस|रिफंड|डिस्काउंट|छूट|मुआवज|"
    r"ரீஃபண்ட்|பணம்\s*திரும்ப|தள்ளுபடி|இழப்பீடு",
    re.I,
)

NOT_ORDERED_RE = re.compile(
    r"(did\s*n'?o?t|never|not|haven'?t|have\s*not)\s+(ever\s+)?(placed|order|ordered|buy|bought)|"
    r"no\s+order|not\s+my\s+order|not\s+ordered|ordered\s+nahi|wrong\s+person|"
    r"order\s+(kiya\s+|kiye\s+|kia\s+|diya\s+)?(hi\s+)?nahi|nahi\s+(kiya|mangaya|manga)\s*(order)?|kabhi\s+order|maine\s+(koi\s+)?order\s+nahi|mangaya\s+nahi|"
    r"ऑर्डर\s*(किया\s*)?(ही\s*)?नहीं|ऑर्डर\s*नहीं\s*किया|आर्डर\s*(ही\s*)?नहीं|ऑर्डर\s*ही\s*नहीं\s*किया|मैंने\s*नहीं\s*(मंगाया|किया)|"
    r"ஆர்டர்\s*(பண்ணல|செய்யவில்லை|பண்ணவில்லை|செய்யல)|நான்\s*ஆர்டர்\s*(செய்ய|பண்ண)",
    re.I,
)

REFUSE_RE = re.compile(
    r"return\s+to\s+(sender|seller)|(don'?t|do\s+not|dont)\s+(deliver|send)|don'?t\s+want|do\s+not\s+want|dont\s+want|no\s+longer\s+(want|need)|not\s+interested|"
    r"cancel|return\s+(it|the|this)|send\s+(it\s+)?back|take\s+it\s+back|refuse|"
    r"nahi\s+(chahiye|chahie|lena|leni|mangna|manga)|no\s+need|don'?t\s+need|dont\s+need|not\s+needed|mat\s+bhej|wapas\s+(bhej|kar)|cancel\s+kar|rto|"
    r"नहीं\s*चाहिए|नही\s*चाहिए|कैंसिल|वापस\s*भेज|नहीं\s*लेना|"
    r"வேண்டாம்|வேணாம்|ரத்து|திருப்பி\s*அனுப்பு|வேண்டாமே",
    re.I,
)

PREPAID_RE = re.compile(
    r"prepaid|pre-paid|upi|payment\s*link|pay\s*link|link\s*(bhej|send)|pay\s*online|online\s*pay|paid\s*online|pay\s*now|already\s*paid|"
    r"gpay|google\s*pay|phonepe|paytm|card|net\s*banking|"
    r"ऑनलाइन|प्रीपेड|यूपीआई|"
    r"ஆன்லைன|ப்ரீபெய்ட|பிரீபெய்ட|யுபிஐ|இணையத்தில்\s*பணம்",
    re.I,
)

YES_RE = re.compile(
    r"(^|\W)(yes|yeah|yep|yup|ok|okay|k|sure|correct|right|confirm|confirmed|done|fine|sounds good|haan|han|ha|"
    r"haanji|ji|theek|thik|sahi|bilkul|pakka|ho\s*jayega|chalega|chalo)(\W|$)|"
    r"हाँ|हां|ठीक|सही|जी\s*हाँ|बिल्कुल|ஆம்|ஆமா|ஆமாம்|சரி|ஓகே|சரியா|சரிதான்",
    re.I,
)
NO_RE = re.compile(
    r"(^|\W)(no|nope|nah|not\s+right|wrong|incorrect|nahi|nahin|nai|na)(\W|$)|"
    r"नहीं|नही|गलत|இல்லை|இல்ல|தவறு|வேண்டாம்",
    re.I,
)

CONFUSED_RE = re.compile(
    r"who\s+(are|is)\s+(you|this)|what\s+is\s+this|kaun|kya\s+hai\s+ye|कौन|யார்|என்ன\s+இது",
    re.I,
)

RESCHEDULE_RE = re.compile(
    r"re-?schedul|try\s+again|deliver\s+(it|again)|send\s+(it\s+)?again|dobara|phir\s+se|dubara|deliver\s+kar|bhej\s+do|"
    r"दोबारा|फिर\s*से|डिलीवर\s*कर|மறுபடி|மீண்டும்|திரும்ப\s*டெலிவரி",
    re.I,
)

HUMAN_RE = re.compile(
    r"human|real\s+person|agent|executive|call\s+me|speak\s+to|talk\s+to|manager|"
    r"insaan|baat\s*karni|baat\s*karna|call\s+karo|फोन\s*करो|कॉल\s*करो|बात\s*करनी|"
    r"பேசணும்|கால்\s*பண்ணுங்க|அழையுங்கள்",
    re.I,
)

OFFTOPIC_HINTS = re.compile(
    r"weather|joke|cricket|movie|song|recipe|bitcoin|stock|politic|election|who\s+won|"
    r"mausam|gaana|film|मौसम|गाना|फिल्म|வானிலை|பாட்டு|படம்",
    re.I,
)


def is_stop(text):
    return bool(STOP_RE.search(norm(text)))


def is_abusive(text):
    return bool(ABUSE_RE.search(norm(text).lower())) if text else False


def asks_money(text):
    return bool(MONEY_ASK_RE.search(norm(text)))


def says_not_ordered(text):
    return bool(NOT_ORDERED_RE.search(norm(text)))


def says_refuse(text):
    t = norm(text)
    return bool(REFUSE_RE.search(t)) and not says_not_ordered(t)


def says_prepaid(text):
    return bool(PREPAID_RE.search(norm(text)))


def says_reschedule(text):
    return bool(RESCHEDULE_RE.search(norm(text)))


def wants_human(text):
    return bool(HUMAN_RE.search(norm(text)))


def is_offtopic(text):
    return bool(OFFTOPIC_HINTS.search(norm(text)))


def is_confused(text):
    return bool(CONFUSED_RE.search(norm(text)))


def yes_no(text):
    """'yes' / 'no' / None. A no that sits next to a yes ('nahi, ok kal') isn't a plain answer."""
    t = norm(text)
    if not t or len(t) > 60:
        return None
    y, n = bool(YES_RE.search(t)), bool(NO_RE.search(t))
    if y and not n:
        return "yes"
    if n and not y:
        return "no"
    return None


# ---------------------------------------------------------------- slots

WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
    "somvar": 0, "mangalvar": 1, "budhvar": 2, "guruvar": 3, "veervar": 3, "shukravar": 4,
    "shanivar": 5, "ravivar": 6, "itwar": 6, "itvar": 6,
    "सोमवार": 0, "मंगलवार": 1, "बुधवार": 2, "गुरुवार": 3, "शुक्रवार": 4, "शनिवार": 5, "रविवार": 6,
    "திங்கள்": 0, "செவ்வாய்": 1, "புதன்": 2, "வியாழன்": 3, "வெள்ளி": 4, "சனி": 5, "ஞாயிறு": 6,
}
MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
    "oct": 10, "nov": 11, "dec": 12,
}

TODAY_RE = re.compile(r"(^|\W)(today|aaj|aj|tonight|abhi|now)(\W|$)|आज|இன்று|இன்னைக்கு|இன்னிக்கு", re.I)
TOMORROW_RE = re.compile(
    r"(^|\W)(tomorrow|tmrw|tmr|tomorow|kal|kl|naalai|naalaiku)(\W|$)|कल|நாளை|நாளைக்கு|நாளைக்",
    re.I,
)
DAYAFTER_RE = re.compile(
    r"day\s+after(\s+tomorrow)?|parso|parson|parsu|परसों|परसो|நாளை\s*மறுநாள்|நாளன்னைக்கு|நாளன்னிக்கு",
    re.I,
)

MORNING_RE = re.compile(r"morning|kaalai|kalai|subah|subha|sawere|सुबह|सवेरे|காலை|காலையில்", re.I)
AFTERNOON_RE = re.compile(r"afternoon|madhiyam|mathiyam|noon|dopahar|dopaher|lunch|दोपहर|மதியம்|மதிய", re.I)
EVENING_RE = re.compile(r"evening|maalai|malai|eve\b|shaam|sham\b|raat|night|शाम|रात|மாலை|மாலையில்|இரவு|ராத்திரி", re.I)

TIME_RE = re.compile(r"(?<![\d/.:-])(\d{1,2})(?::(\d{2}))?\s*(am|pm|baje|bje|बजे|மணி)", re.I)


def _strip_numbers_for_time(t):
    t = re.sub(r"(?<!\d)[1-9]\d{5}(?!\d)", " ", t)  # pincodes
    t = re.sub(r"(?<!\d)\d{10,}(?!\d)", " ", t)
    return t


AFTER_HOUR_RE = re.compile(r"\b(?:after|around|by|at|before|till|from)\s+(\d{1,2})(?::\d{2})?(?!\d)(?!\s*(?:st|nd|rd|th|/|-))", re.I)


def parse_slot(text, today, allow_weekday=True):
    """Return (date|None, slot|None, hint) where hint is a short note on a problem."""
    t = _strip_numbers_for_time(norm(text)).lower()
    d = None

    if DAYAFTER_RE.search(t):
        d = today + timedelta(days=2)
    elif TOMORROW_RE.search(t):
        d = today + timedelta(days=1)
    elif TODAY_RE.search(t):
        d = today

    if d is None:
        m = re.search(r"(?<!\d)(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?(?!\d)", t)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            d = _safe_date(today, a, b)
    if d is None:
        m = re.search(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?(" + "|".join(MONTHS) + r")[a-z]*", t)
        if m:
            d = _safe_date(today, int(m.group(1)), MONTHS[m.group(2)])
    if d is None:
        m = re.search(r"(" + "|".join(MONTHS) + r")[a-z]*\s*(\d{1,2})(?:st|nd|rd|th)?(?!\d)", t)
        if m:
            d = _safe_date(today, int(m.group(2)), MONTHS[m.group(1)])
    if d is None and allow_weekday:
        for w, idx in WEEKDAYS.items():
            if re.search(r"(^|[^a-z])" + re.escape(w) + r"($|[^a-z])", t) if w.isascii() else w in t:
                delta = (idx - today.weekday()) % 7
                d = today + timedelta(days=delta)
                break
    if d is None:
        # bare "on the 27th" / "27 ko"
        m = re.search(r"(?<![\d:])(\d{1,2})(?:st|nd|rd|th)\b", t)
        if m:
            day = int(m.group(1))
            for off in range(0, 40):
                c = today + timedelta(days=off)
                if c.day == day:
                    d = c
                    break

    slot = None
    if MORNING_RE.search(t):
        slot = "morning"
    elif AFTERNOON_RE.search(t):
        slot = "afternoon"
    elif EVENING_RE.search(t):
        slot = "evening"
    if slot is None:
        m = TIME_RE.search(t)
        if m:
            h = int(m.group(1)) % 24
            suffix = m.group(3).lower()
            if suffix == "pm" and h < 12:
                h += 12
            elif suffix == "am" and h == 12:
                h = 0
            elif suffix not in ("am", "pm") and 1 <= h <= 7:
                h += 12          # "5 baje" in a delivery context means evening
            slot = "morning" if h < 12 else ("afternoon" if h < 16 else "evening")
    if slot is None:
        m = AFTER_HOUR_RE.search(t)
        if m and 1 <= int(m.group(1)) <= 12:
            h = int(m.group(1))
            if h <= 7:
                h += 12
            slot = "morning" if h < 12 else ("afternoon" if h < 16 else "evening")

    return d, slot


def _safe_date(today, day, month):
    for yr in (today.year, today.year + 1):
        try:
            c = date(yr, month, day)
        except ValueError:
            continue
        if c >= today:
            return c
    # "dd/mm" that is really "mm/dd"
    try:
        c = date(today.year, day, month)
        if c >= today:
            return c
    except ValueError:
        pass
    return None


def is_relative_day(text):
    """True when the customer picked the day with today / tomorrow / day after tomorrow."""
    t = norm(text).lower()
    return bool(DAYAFTER_RE.search(t) or TOMORROW_RE.search(t) or TODAY_RE.search(t))


def valid_window(today):
    """Dates the TMS will accept: today..today+3, no Sundays."""
    return [today + timedelta(days=i) for i in range(0, 4) if (today + timedelta(days=i)).weekday() != 6]


def check_date(d, today):
    """None when fine, otherwise a short reason code."""
    if d < today:
        return "past"
    if d > today + timedelta(days=3):
        return "too_far"
    if d.weekday() == 6:
        return "sunday"
    return None


# ---------------------------------------------------------------- address

PIN_RE = re.compile(r"(?<!\d)([1-9]\d{5})(?!\d)")
# landmark comes after these words ("near X")...
LANDMARK_PRE_RE = re.compile(
    r"(?:landmark|near(?:by)?|opp(?:osite)?\.?|behind|next\s+to|beside)\s*[:\-]?\s*([^,\n]+)", re.I)
# ...and before these ("X ke paas", "X அருகில்")
LANDMARK_POST_RE = re.compile(
    r"([^,\n]+?)\s+(?:ke\s+paas|ke\s+pass|ke\s+saamne|ke\s+samne|ke\s+peeche|के\s*पास|के\s*सामने|के\s*पीछे|"
    r"अरुकिल|அருகில்|அருகே|பக்கத்தில்|எதிரில்|எதிரே|பின்னால்)(?![\w])", re.I)
LANDMARK_HINDI_PRE_RE = re.compile(r"(?:लैंडमार्क|landmark)\s*[:\-]?\s*([^,\n]+)", re.I)

PIN_LABEL_RE = re.compile(r"\b(?:pin\s*code|pincode|pin)\b\s*[:\-]?|पिन\s*कोड\s*[:\-]?|பின்\s*கோடு\s*[:\-]?", re.I)
LEADIN_RE = re.compile(
    r"^\s*(?:the\s+)?(?:my\s+)?(?:full\s+)?(?:address\s*(?:is|:)?|it\s+is|it's|its|this\s+is|here\s+is|"
    r"mera\s+pata|pata\s+hai|yeh\s+hai|ye\s+hai|पता\s*(?:है)?|यह\s+है|ये\s+है|முகவரி\s*:?|இது)\s*[:\-]?\s*", re.I)


def find_pincode(text):
    m = PIN_RE.search(norm(text))
    return m.group(1) if m else None


def _drop_leadin_sentences(t):
    """"Address galat hai. Flat 302, ..." -> "Flat 302, ...": a leading sentence with no digits
    is chatter when a later one carries the address."""
    parts = re.split(r"(?<=[.!?।])\s+", t.strip())
    while len(parts) > 1 and not re.search(r"\d", parts[0]) and len(parts[0].split()) >= 2 and len(parts[0]) >= 8 \
            and any(re.search(r"\d", p) for p in parts[1:]):
        parts.pop(0)
    return " ".join(parts)


def parse_address(text):
    """Pull whatever address pieces are in a message: line1, landmark, city, pincode."""
    t = _drop_leadin_sentences(norm(text))
    out = {}
    pin = find_pincode(t)
    if pin:
        out["pincode"] = pin
        t = PIN_RE.sub(" ", t)
    t = PIN_LABEL_RE.sub(" ", t)

    landmark = None
    m = LANDMARK_PRE_RE.search(t) or LANDMARK_HINDI_PRE_RE.search(t)
    if m:
        landmark = m.group(1)
        t = t[: m.start()] + " " + t[m.end():]
    else:
        m2 = LANDMARK_POST_RE.search(t)
        if m2:
            landmark = m2.group(1).split(",")[-1]
            t = t[: m2.start(1)] + " " + t[m2.end():]
    if landmark:
        landmark = landmark.strip(" ,.-:")
        if landmark:
            out["landmark"] = landmark[:80]

    # a delivery day typed after the address ("..., tomorrow evening") is for the slot, not the address
    t = re.sub(r"(?i)\b(?:(?:deliver|delivery|send|come)\s+)?(?:(?:on|by)\s+)?(?:day after tomorrow|tomorrow|tmrw|today|aaj|kal|parso)\b(?:\s+(?:morning|afternoon|evening|night|subah|shaam|dopahar))?", " ", t)
    t = re.sub(r"(?i)\b(full\s+address|my\s+address\s+is|address\s*(is|:)|mera\s+pata|pata\s+hai|please|pls)\b[:\s-]*", " ", t)
    t = LEADIN_RE.sub("", t)
    parts = [p.strip(" .-:") for p in re.split(r"[,\n;]", t) if p.strip(" .-:")]
    parts = [p for p in parts if len(re.findall(r"[^\W_]", p)) >= 2]
    if parts:
        line = ", ".join(parts)
        if len(parts) >= 3:
            out["city_guess"] = parts[-1][:40]
        if len(line) >= 6:
            out["line1"] = line[:160]
    return out


def looks_like_address(text):
    a = parse_address(text)
    return bool(a.get("line1") and (a.get("pincode") or len(a["line1"]) > 15))


CITIES = {
    "mumbai": "Mumbai", "bombay": "Mumbai", "navi mumbai": "Navi Mumbai", "thane": "Thane", "delhi": "Delhi",
    "new delhi": "Delhi", "noida": "Noida", "gurgaon": "Gurugram", "gurugram": "Gurugram", "ghaziabad": "Ghaziabad",
    "faridabad": "Faridabad", "bengaluru": "Bengaluru", "bangalore": "Bengaluru", "chennai": "Chennai",
    "madras": "Chennai", "hyderabad": "Hyderabad", "pune": "Pune", "kolkata": "Kolkata", "calcutta": "Kolkata",
    "ahmedabad": "Ahmedabad", "surat": "Surat", "jaipur": "Jaipur", "lucknow": "Lucknow", "kanpur": "Kanpur",
    "indore": "Indore", "bhopal": "Bhopal", "nagpur": "Nagpur", "patna": "Patna", "chandigarh": "Chandigarh",
    "coimbatore": "Coimbatore", "madurai": "Madurai", "trichy": "Tiruchirappalli", "tiruchirappalli": "Tiruchirappalli",
    "salem": "Salem", "kochi": "Kochi", "cochin": "Kochi", "thiruvananthapuram": "Thiruvananthapuram",
    "visakhapatnam": "Visakhapatnam", "vizag": "Visakhapatnam", "vadodara": "Vadodara", "rajkot": "Rajkot",
    "ludhiana": "Ludhiana", "amritsar": "Amritsar", "dehradun": "Dehradun", "ranchi": "Ranchi",
    "bhubaneswar": "Bhubaneswar", "guwahati": "Guwahati", "mysore": "Mysuru", "mysuru": "Mysuru",
    "nashik": "Nashik", "agra": "Agra", "varanasi": "Varanasi", "meerut": "Meerut", "vellore": "Vellore",
    "chennai": "Chennai", "tirunelveli": "Tirunelveli", "erode": "Erode",
    "चेन्नई": "Chennai", "मुंबई": "Mumbai", "दिल्ली": "Delhi", "जयपुर": "Jaipur", "पुणे": "Pune",
    "बेंगलुरु": "Bengaluru", "बैंगलोर": "Bengaluru", "हैदराबाद": "Hyderabad", "लखनऊ": "Lucknow", "इंदौर": "Indore",
    "கோயம்புத்தூர்": "Coimbatore", "சென்னை": "Chennai", "மதுரை": "Madurai", "திருச்சி": "Tiruchirappalli",
    "பெங்களூரு": "Bengaluru", "சேலம்": "Salem", "ஈரோடு": "Erode", "வேலூர்": "Vellore",
}
_CITY_KEYS = sorted(CITIES, key=len, reverse=True)


def find_city(text):
    t = norm(text).lower()
    for k in _CITY_KEYS:
        if k.isascii():
            if re.search(r"(?<![a-z])" + re.escape(k) + r"(?![a-z])", t):
                return CITIES[k]
        elif k in t:
            return CITIES[k]
    return None