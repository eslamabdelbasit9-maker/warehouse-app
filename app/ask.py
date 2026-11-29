"""خانة «اسأل البرنامج»: تحويل جملة عربية حرة لطلب محدد (الفترة + نوع الطلب + الاسم) ومطابقة الأسماء.
كله قواعد ثابتة جوه البرنامج — من غير أي خدمة خارجية ولا ذكاء اصطناعي، فمفيش بيانات بتطلع بره.
الملف ده منطق بس (من غير قاعدة بيانات)؛ الصفحة نفسها والصلاحيات في main.py."""
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from difflib import SequenceMatcher, get_close_matches
from functools import lru_cache

# ---------------- توحيد الكتابة ----------------
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_DIAC = re.compile(r"[ً-ْٰـ]")          # التشكيل والتطويل
_BIDI = re.compile(r"[‎‏‪-‮]")


def norm(s):
    """«الشّامل الجديد (صبيا)» → «الشامل الجديد صبيا»: أرقام لاتينية، من غير تشكيل، أ/إ/آ=ا، ة=ه، ى=ي."""
    s = _BIDI.sub("", (s or "").translate(_DIGITS).lower())
    s = _DIAC.sub("", s)
    s = re.sub("[أإآٱ]", "ا", s).replace("ة", "ه").replace("ى", "ي").replace("ؤ", "و").replace("ئ", "ي")
    s = re.sub(r"[^\w\s/.\-]", " ", s)                       # نسيب / . - عشان التواريخ والمقاسات (3/4، 1.5)
    s = re.sub(r"(?<!\d)[.\-/]+|[.\-/]+(?!\d)", " ", s)      # ونشيلهم لو مش بين رقمين
    return re.sub(r"\s+", " ", s).strip()


def _has_digit(t):
    return any(ch.isdigit() for ch in t)


def bare(tok):
    """الكلمة من غير «ال» و«لل» — «الشامل» و«للشامل» و«شامل» كلهم واحد."""
    if _has_digit(tok):
        return tok
    for p in ("لل", "ال"):
        if tok.startswith(p) and len(tok) - len(p) >= 3:
            return tok[len(p):]
    return tok


@lru_cache(maxsize=65536)
def name_tokens(name):
    """كلمات الاسم بعد التوحيد (محفوظة في الذاكرة — أسماء الأصناف والموردين بتتكرر في كل سؤال)."""
    return tuple(bare(t) for t in norm(name).split())


# ---------------- الفترة ----------------
MONTH_NAMES = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
_MONTHS = {norm(n): i + 1 for i, n in enumerate(MONTH_NAMES)}
_MONTHS.update({"يونيه": 6, "يوليه": 7, "اوغسطس": 8, "ابريل": 4, "فبرير": 2, "نوفمبير": 11, "ديسمبير": 12, "اكتوبير": 10})
_MON = "|".join(sorted(_MONTHS, key=len, reverse=True))
_TO = r"(?:الي|لغايه|لحد|حتي|ل|-)"
_DAY = r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{1,2}-\d{1,2}(?:-\d{2,4})?|\d{1,2}\.\d{1,2}(?:\.\d{2,4})?)"


def _month_end(y, m):
    return date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


def _day(s, today, year=None):
    """«5/10» أو «5/10/2026» أو «2026-10-05» → (التاريخ، هل السنة مكتوبة)."""
    p = [int(x) for x in re.split(r"[/\-.]", s)]
    try:
        if len(p) == 3 and p[0] > 31:
            return date(p[0], p[1], p[2]), True
        if len(p) == 3:
            return date(p[2] + (2000 if p[2] < 100 else 0), p[1], p[0]), True
        if len(p) == 2:
            return date(year or today.year, p[1], p[0]), False
    except ValueError:
        pass
    return None, False


def _mon(s):
    return _MONTHS.get(s) or (int(s) if s.isdigit() and 1 <= int(s) <= 12 else None)


def _month_year(m, y, today):
    """شهر من غير سنة = آخر مرة عدّى فيها الشهر ده (شهر 12 وإحنا في نوفمبر = ديسمبر اللي فات)."""
    return int(y) if y else (today.year - 1 if m > today.month else today.year)


def parse_period(text, today=None):
    """يطلّع الفترة من الجملة (بعد norm) ويرجّع (من، إلى، وصف الفترة، باقي الجملة)."""
    today = today or date.today()

    def cut(m):
        return re.sub(r"\s+", " ", text[:m.start()] + " " + text[m.end():]).strip()

    # من 1/10 إلى 31/10
    m = (re.search(rf"\bمن\s+(?:يوم\s+|تاريخ\s+)?({_DAY})(?:\s*{_TO}\s*|\s+)(?:يوم\s+|تاريخ\s+)?({_DAY})", text)
         or re.search(rf"(?<![\d/.\-])({_DAY})\s*(?:الي|لغايه|لحد|حتي|-)\s*({_DAY})", text))   # «1/10-31/10» من غير «من»
    if m:
        a, ya = _day(m.group(1), today)
        b, yb = _day(m.group(2), today, a.year if a else None)
        if a and b:
            if ya and not yb:
                b = _day(m.group(2), today, a.year)[0] or b
            if yb and not ya:
                a = _day(m.group(1), today, b.year)[0] or a
            if not (ya or yb) and a > today:               # من غير سنة والتاريخ لسه ماجاش = السنة اللي فاتت
                a, b = _day(m.group(1), today, today.year - 1)[0] or a, _day(m.group(2), today, today.year - 1)[0] or b
            if b < a:
                a, b = b, a
            return a, b, f"من {a} إلى {b}", cut(m)
    # من شهر 3 لشهر 6 / من يناير لمارس
    m = (re.search(rf"\bمن\s+شهر\s+(\d{{1,2}}|{_MON})\s*{_TO}\s*(?:شهر\s+)?(\d{{1,2}}|{_MON})(?:\s+(?:سنه\s+|عام\s+)?(20\d\d))?", text)
         or re.search(rf"\bمن\s+({_MON})\s*{_TO}\s*({_MON})(?:\s+(?:سنه\s+|عام\s+)?(20\d\d))?", text))
    if m and _mon(m.group(1)) and _mon(m.group(2)):
        m1, m2 = _mon(m.group(1)), _mon(m.group(2))
        y = _month_year(max(m1, m2), m.group(3), today)
        a, b = date(y, min(m1, m2), 1), _month_end(y, max(m1, m2))
        return a, b, f"من {MONTH_NAMES[a.month - 1]} إلى {MONTH_NAMES[b.month - 1]} {y}", cut(m)
    # الشهر ده / الشهر اللي فات
    m = re.search(r"\b(?:الشهر (?:ده|دا|الحالي|الجاري)|هذا الشهر|شهر الحالي)\b", text)
    if m:
        a = today.replace(day=1)
        return a, _month_end(a.year, a.month), f"{MONTH_NAMES[a.month - 1]} {a.year}", cut(m)
    m = re.search(r"\b(?:الشهر (?:اللي|الي) (?:فات|قبله)|الشهر (?:الماضي|السابق|الفايت))\b", text)
    if m:
        b = today.replace(day=1) - timedelta(days=1)
        return b.replace(day=1), b, f"{MONTH_NAMES[b.month - 1]} {b.year}", cut(m)
    # شهر 10 / شهر أكتوبر 2026 / أكتوبر / 10/2026
    m = (re.search(rf"\b(?:[لبف]|في )?شهر\s*(\d{{1,2}}|{_MON})(?:\s*[/\-]?\s*(20\d\d))?\b", text)
         or re.search(rf"\b({_MON})\b(?:\s+(?:سنه\s+|عام\s+)?(20\d\d))?", text)
         or re.search(r"(?<![\d/.\-])(\d{1,2})[/\-](20\d\d)\b", text))
    if m and _mon(m.group(1)):
        mo = _mon(m.group(1))
        y = _month_year(mo, m.group(2), today)
        return date(y, mo, 1), _month_end(y, mo), f"{MONTH_NAMES[mo - 1]} {y}", cut(m)
    # السنة
    m = re.search(r"\b(?:(?:السنه|العام) (?:دي|ده|الحاليه|الحالي|الجاريه|الجاري)|(?:هذه السنه|هذا العام))\b", text)
    if m:
        return date(today.year, 1, 1), date(today.year, 12, 31), f"سنة {today.year}", cut(m)
    m = re.search(r"\b(?:السنه (?:اللي|الي) فاتت|(?:السنه|العام) (?:الماضيه|الماضي|السابقه|السابق))\b", text)
    if m:
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), f"سنة {today.year - 1}", cut(m)
    m = re.search(r"\b(?:سنه|عام|خلال|في)\s+(20\d\d)\b", text)
    if m:
        y = int(m.group(1))
        return date(y, 1, 1), date(y, 12, 31), f"سنة {y}", cut(m)
    # يوم محدد / النهارده / امبارح / آخر 30 يوم
    m = re.search(rf"\b(?:يوم|بتاريخ|تاريخ)\s+({_DAY})", text) or re.search(r"(?<![\d/.\-])(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2}-\d{1,2}-\d{2,4}|\d{1,2}\.\d{1,2}\.\d{2,4})(?![\d/.\-])", text)
    if m:
        d, has_y = _day(m.group(1), today)
        if d:
            if not has_y and d > today:
                d = _day(m.group(1), today, today.year - 1)[0] or d
            return d, d, f"يوم {d}", cut(m)
    m = re.search(r"\b(?:النهارده|انهارده|النهار ده|اليوم)\b", text)
    if m:
        return today, today, f"اليوم {today}", cut(m)
    m = re.search(r"\b(?:امبارح|امس|البارحه)\b", text)
    if m:
        d = today - timedelta(days=1)
        return d, d, f"أمس {d}", cut(m)
    m = re.search(r"\bاخر\s+(\d{1,3})\s+(?:يوم|ايام)\b", text) or re.search(r"\bاخر\s+(اسبوع)\b", text)
    if m:
        n = 7 if m.group(1) == "اسبوع" else max(1, int(m.group(1)))
        a = today - timedelta(days=n - 1)
        return a, today, f"آخر {n} يوم", cut(m)
    return None, None, "", text


# ---------------- نوع الطلب ----------------
# كلمات بتحدد «إيه» (مورد/عميل/صنف/وحدة) وكلمات بتحدد «عايز إيه» (كشف/رصيد/فواتير/حركة/استلام/صرف)
TYPE_WORDS = {
    "supplier": {"مورد", "موردين", "مورده"},
    "customer": {"عميل", "عملاء", "زبون"},
    "item": {"صنف", "اصناف", "مخزون", "كميه", "قطعه"},
    "unit": {"وحده", "وحدات"},
}
VERB_WORDS = {
    "statement": {"كشف", "حساب", "كشوف"},
    "balance": {"رصيد", "ارصده", "مستحق", "مستحقات", "مديونيه", "باقي", "متبقي", "كام"},
    "invoices": {"فواتير", "فاتوره", "مشتريات"},
    "moves": {"حركه", "حركات", "كارت", "كرت"},
    "receive": {"استلام", "استلم", "ادخال", "ادخل", "توريد"},
    "issue": {"صرف", "اصرف", "منصرف"},
    "new": {"اعمل", "سجل", "تسجيل", "اضافه", "اضف", "ضيف"},
}
# «جديد» بتبقى أمر بس بعد كلمة زي «وارد جديد» / «طلب جديد» — غير كده جزء من اسم («الشامل الجديد»)
NEW_AFTER = {"وارد", "استلام", "صرف", "طلب", "فاتوره", "امر", "تحويل", "قيد"}
# كلمات مالهاش معنى في المطابقة («عايز»، «هات»، «لو سمحت»…)
STOP = {"عايز", "عاوز", "عايزين", "اريد", "نريد", "ابغي", "ابغا", "ابي", "نبغي", "نبي", "بغيت", "ودي", "محتاج", "ممكن",
        "هات", "هاتلي", "هاتلنا", "جيب", "جيبلي", "اديني", "عطني", "اعطني", "اعرض", "اعرضلي", "ورني", "وريني", "وريلي",
        "اظهر", "اظهرلي", "طلع", "طلعلي", "افتح", "افتحلي", "شوف", "شوفلي", "لو", "سمحت", "فضلك", "لي", "ليا", "عن", "علي",
        "في", "من", "الي", "بتاع", "بتاعه", "بتاعت", "خاص", "هو", "هي", "كم", "ايه", "ما", "هل", "اللي", "الي", "ده", "دي",
        "هذا", "هذه", "عند", "عندنا", "لدي", "موجود", "حاليا", "الان", "دلوقتي", "كل", "جميع", "اجمالي", "مجموع", "عرض",
        "بيان", "تقرير", "عليه", "عليها", "له", "لها", "يا", "و", "او", "مع", "موقع", "فرع", "مستودع", "مخزن", "خلال",
        "فتره", "بتاريخ", "تاريخ", "شهر", "سنه", "عام", "طلب", "نموذج", "صفحه", "شاشه",
        "حق", "حقت", "حقه", "حقها", "تبع", "تبعه", "تبعها", "مال", "مالت", "بتوع", "بس", "فقط", "كمان", "ايضا"}
# كلمات عامة في أسماء الشركات — وجودها أو غيابها ما يفرقش
GENERIC = {"موسسه", "شركه", "تجاريه", "تجاره", "محدوده", "مصنع", "محل", "محلات", "مجموعه", "مقاولات", "عامه", "صناعه", "صناعيه"}
# الناس بتسمّي الوحدة بنوعها («خلاطة اسفلت نجران») حتى لو اسمها المسجّل «اسفلت» أو «الخلاطة» — فالنوع بيتضاف لنص المطابقة
UNIT_KIND_TEXT = {"asphalt": "خلاطة اسفلت", "crusher": "كسارة", "concrete": "محطة خرسانة خلاطة", "transport": "نقل معدات"}
UNIT_WORDS = {"خلاطه", "خلاطات", "اسفلت", "كساره", "كسارات", "خرسانه", "محطه"}   # كلام عام عن وحدة من غير اسم صنف/مورد
RAW_WORDS = {"خام", "خامات"}
SPARE_WORDS = {"غيار", "اسبير"}


@dataclass
class Ask:
    raw: str = ""
    d_from: date | None = None
    d_to: date | None = None
    period: str = ""
    tokens: list = field(default_factory=list)     # كل كلمات الجملة بعد شيل الفترة
    types: set = field(default_factory=set)
    verbs: set = field(default_factory=set)
    rest: list = field(default_factory=list)       # اللي فاضل = الاسم المطلوب (مورد/صنف/عميل/وحدة)
    raw_kind: str = ""                             # raw | spare لو مكتوب «مواد خام» أو «قطع غيار»


def parse(q, today=None):
    text = norm(q)
    f, t, label, rest_text = parse_period(text, today)
    a = Ask(raw=(q or "").strip(), d_from=f, d_to=t, period=label, tokens=[bare(x) for x in rest_text.split()])
    return a


def classify(a, tokens=None):
    """يقسّم الكلمات: نوع الطلب، المطلوب، والباقي (الاسم). tokens = الكلمات بعد شيل اسم الموقع."""
    toks = list(a.tokens if tokens is None else tokens)
    a.types, a.verbs, a.rest, a.raw_kind = set(), set(), [], ""
    skip = set()   # «مواد خام» / «قطع غيار» بتحدد النوع ومش جزء من الاسم
    for i, t in enumerate(toks):
        kind = "raw" if t in RAW_WORDS else "spare" if t in SPARE_WORDS else ""
        if kind:
            a.raw_kind = kind
            skip.add(i)
            if i and toks[i - 1] in ("مواد", "قطع"):
                skip.add(i - 1)
    for i, t in enumerate(toks):
        if i in skip:
            continue
        if t in ("جديد", "جديده") and i and toks[i - 1] in NEW_AFTER:
            a.verbs.add("new")
            continue
        hit = False
        for k, ws in TYPE_WORDS.items():
            if t in ws:
                a.types.add(k); hit = True
        for k, ws in VERB_WORDS.items():
            if t in ws:
                a.verbs.add(k); hit = True
        if hit or t in STOP:
            continue
        a.rest.append(t)
    a.rest = [t for t in a.rest if t not in GENERIC] or a.rest
    return a


# ---------------- مطابقة الأسماء ----------------
def find_site(tokens, sites):
    """sites = [(الموقع، [اسمه، كوده])]. يرجّع (الموقع أو None، الكلمات من غير اسم الموقع).
    بيقبل «نجران» و«بنجران» و«لمكة» و«في الكدمى»."""
    def forms(t):
        out = {t, bare(t)}
        for p in ("بال", "فال", "وال", "ب", "ل", "ف", "و"):
            if t.startswith(p) and len(t) - len(p) >= 3:
                out.add(bare(t[len(p):]))
        return out

    best = None
    for site, names in sites:
        for nm in names:
            seq = list(name_tokens(nm))
            if not seq:
                continue
            for i in range(len(tokens) - len(seq) + 1):
                if all(seq[j] in forms(tokens[i + j]) for j in range(len(seq))):
                    if best is None or len(seq) > best[2]:
                        best = (site, i, len(seq))
    if not best:
        # الموقع اسمه أكتر من كلمة («الكدمي جازان») والمستخدم كتب كلمة واحدة منه: نقبلها لو الكلمة دي في موقع واحد بس
        own = {}
        for site, names in sites:
            for w in set(name_tokens(names[0])) if names else ():
                if len(w) >= 3 and not _has_digit(w) and w not in UNIT_WORDS and w not in STOP and w not in GENERIC:
                    own.setdefault(w, []).append(site)
        for i, t in enumerate(tokens):
            hit = [own[w][0] for w in forms(t) if len(own.get(w, ())) == 1]
            if hit:
                return hit[0], tokens[:i] + tokens[i + 1:]
        return None, list(tokens)
    site, i, n = best
    return site, tokens[:i] + tokens[i + n:]


def rank(q_tokens, entries, limit=6, min_cov=0.6):
    """ترتيب الأسماء الأقرب للمكتوب. entries = [(أي كائن، النص)]. يرجّع [(الدرجة 0..1، الكائن)].
    بيستحمل غلطة إملائية في الكلمة، لكن المقاسات والأرقام (3/4، 6205) لازم تتطابق بالظبط."""
    q = [t for t in q_tokens if t]
    if not q:
        return []
    cand = [(obj, name_tokens(text)) for obj, text in entries]
    vocab = {t for _, ts in cand for t in ts}
    words = [v for v in vocab if not _has_digit(v)]
    sims = {}
    for qt in set(q):
        m = {qt: 1.0} if qt in vocab else {}
        if not _has_digit(qt) and len(qt) >= 3:
            for v in words:
                if v in m:
                    continue
                if v.startswith(qt):
                    m[v] = 0.9
                elif qt in v or (len(v) >= 4 and v in qt):
                    m[v] = 0.8
            if not m:   # مفيش تطابق مباشر = غالبًا غلطة إملائية، ندوّر على الأقرب
                for v in get_close_matches(qt, words, n=8, cutoff=0.78):
                    m[v] = 0.85 * SequenceMatcher(None, qt, v).ratio()
        sims[qt] = m
    out = []
    for obj, ts in cand:
        if not ts:
            continue
        tset, got, used = set(ts), 0.0, set()
        for qt in q:
            best, bv = 0.0, None
            for v in tset:
                s = sims[qt].get(v, 0.0)
                if s > best:
                    best, bv = s, v
            got += best
            if bv:
                used.add(bv)
        cov = got / len(q)
        if cov < min_cov:
            continue
        out.append((round(0.8 * cov + 0.2 * len(used) / len(tset), 4), obj))
    out.sort(key=lambda x: -x[0])
    return out[:limit]


# ---------------- اختصارات الصفحات ----------------
# (المفتاح، الاسم، الرابط، العبارات، الأدوار — None = أي مستخدم، باراميتر الموقع، باراميترات الفترة)
PAGES = [
    ("home", "لوحة المتابعة", "/", ["لوحه المتابعه", "الرئيسيه", "لوحه", "داشبورد"], None, None, None),
    ("approvals", "الاعتمادات", "/approvals", ["اعتمادات", "اعتماد", "طلبات بانتظاري"], "approver", None, None),
    ("requests", "الطلبات", "/requests", ["طلبات الصرف", "طلبات"], None, "site", None),
    ("reports", "التقارير", "/reports", ["تقارير"], ("engineer", "manager", "final", "admin"), "site", ("date_from", "date_to")),
    ("sales", "المبيعات", "/sales", ["مبيعات", "مستخلصات"], ("manager", "final"), None, None),
    ("stock", "أرصدة قطع الغيار", "/stock", ["ارصده قطع غيار", "مخزون قطع غيار", "قطع غيار"], None, "site", ("date_from", "date_to")),
    ("raw", "أرصدة المواد الخام", "/raw-stock", ["ارصده مواد خام", "مخزون مواد خام", "مواد خام", "خامات"], None, "site", ("date_from", "date_to")),
    ("production", "إنتاج الكسارات", "/production", ["انتاج كسارات", "انتاج كساره", "انتاج"], None, "site", ("date_from", "date_to")),
    ("unit", "كشف حساب الوحدة", "/unit-statement", ["كشف حساب وحده", "حساب وحده"], None, "site", ("from", "to")),
    ("crusher_sales", "مبيعات الكسارة", "/crusher-sales", ["مبيعات كساره", "مبيعات كسارات"], None, "site", ("from", "to")),
    ("purchases", "أوامر الشراء", "/purchases", ["اوامر شراء", "امر شراء", "اوامر"], ("storekeeper", "accountant", "manager", "final"), "site", None),
    ("payables", "أرصدة الموردين", "/payables", ["ارصده موردين", "رصيد موردين", "مستحقات موردين", "مديونيه موردين", "سداد موردين"], ("accountant", "manager", "final"), None, None),
    ("sinv", "فواتير البيع", "/sales-invoices", ["فواتير بيع", "فواتير مبيعات"], ("accountant", "manager", "final"), None, ("date_from", "date_to")),
    ("customers", "العملاء", "/customers", ["عملاء"], ("accountant", "manager", "final"), None, None),
    ("receivables", "أرصدة العملاء", "/receivables", ["ارصده عملاء", "رصيد عملاء", "مستحقات عملاء", "مديونيه عملاء", "اعمار ديون"], ("accountant", "manager", "final"), None, None),
    ("employees", "الموظفين", "/employees", ["موظفين", "موظف"], ("hr", "accountant", "manager", "final"), None, None),
    ("attendance", "الحضور الشهري", "/attendance", ["حضور", "غياب"], ("hr", "accountant", "manager", "final"), None, None),
    ("advances", "السلف", "/advances", ["سلف", "سلفه"], ("hr", "accountant", "manager", "final"), None, None),
    ("payroll", "مسيرات الرواتب", "/payroll", ["مسيرات رواتب", "رواتب", "مسير"], ("hr", "accountant", "manager", "final"), None, None),
    ("accounts", "شجرة الحسابات", "/accounts", ["شجره حسابات", "دليل حسابات"], ("accountant", "manager", "final"), None, None),
    ("journal", "القيود اليومية", "/journal", ["قيود يوميه", "قيود", "قيد"], ("accountant", "manager", "final"), "site", ("date_from", "date_to")),
    ("ledger", "دفتر الأستاذ", "/ledger", ["دفتر استاذ", "استاذ"], ("accountant", "manager", "final"), "site", ("date_from", "date_to")),
    ("trial", "ميزان المراجعة", "/trial-balance", ["ميزان مراجعه", "ميزان"], ("accountant", "manager", "final"), "site", ("date_from", "date_to")),
    ("statements", "القوائم المالية", "/statements", ["قوايم ماليه", "قايمه دخل", "ميزانيه", "ارباح وخساير"], ("accountant", "manager", "final"), "site", ("date_from", "date_to")),
    ("stagnant", "الأصناف الراكدة", "/stagnant", ["اصناف راكده", "راكد", "رواكد"], ("engineer", "manager", "final", "storekeeper"), "site", None),
    ("receipts", "الوارد", "/receipts", ["فواتير وارد", "وارد"], None, "site", ("date_from", "date_to")),
    ("suppliers", "الموردين", "/suppliers", ["موردين"], ("storekeeper", "engineer", "manager", "final", "admin"), "site", ("from", "to")),
    ("transfers", "التحويلات", "/transfers", ["تحويلات", "تحويل"], ("storekeeper", "transfer"), "site", None),
    ("custody", "الأصول", "/custody", ["اصول", "عهد", "عهده", "ادوات سلامه"], None, "site", None),
]


def match_pages(tokens):
    """الصفحات اللي عبارتها موجودة في الجملة: [(عدد كلمات العبارة، بيانات الصفحة، الكلمات الفاضلة)] — العبارة الأطول أولاً.
    العبارة اللي جوه عبارة أطول منها بتتشال («الموردين» جوه «رصيد الموردين»)."""
    found = []
    for pg in PAGES:
        best = None
        for ph in pg[3]:
            seq = list(name_tokens(ph))
            for i in range(len(tokens) - len(seq) + 1):
                if tokens[i:i + len(seq)] == seq and (best is None or len(seq) > best[1]):
                    best = (i, len(seq))
        if best:
            found.append((best[0], best[1], pg))
    out = []
    for i, n, pg in found:
        if any(j <= i and i + n <= j + m and m > n for j, m, _ in found):
            continue
        out.append((n, pg, [t for t in tokens[:i] + tokens[i + n:] if t not in STOP]))
    out.sort(key=lambda x: (-x[0], len(x[2])))
    return out
