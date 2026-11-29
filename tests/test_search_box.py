"""خانة «اسأل البرنامج»: فهم الجملة (الفترة، النوع، الاسم) + إن كل نتيجة بصلاحيات ومواقع المستخدم."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import tests.test_flow  # noqa: F401  (يضبط قاعدة بيانات الاختبار)
from app import accounting as AC
from app import ask as A
from app import services as S
from app.db import SessionLocal
from app.main import app, init_db
from app.models import (Customer, Item, OpeningBalance, Receipt, ReceiptLine, SalesInvoice, SalesInvoiceLine, Site, Supplier,
                        SupplierPayment, Unit, User)

T = date(2026, 11, 29)


# ---------------- فهم الجملة (من غير قاعدة بيانات) ----------------
@pytest.mark.parametrize("q, d_from, d_to", [
    ("كشف حساب مورد الشامل شهر 10", date(2026, 10, 1), date(2026, 10, 31)),
    ("شهر ١٠", date(2026, 10, 1), date(2026, 10, 31)),                       # أرقام عربية
    ("الوارد شهر 12", date(2025, 12, 1), date(2025, 12, 31)),                # شهر لسه ماجاش = السنة اللي فاتت
    ("انتاج أكتوبر 2025", date(2025, 10, 1), date(2025, 10, 31)),
    ("الوارد 10/2026", date(2026, 10, 1), date(2026, 10, 31)),
    ("الوارد الشهر ده", date(2026, 11, 1), date(2026, 11, 30)),
    ("الوارد الشهر اللى فات", date(2026, 10, 1), date(2026, 10, 31)),
    ("فواتير من 1/10 إلى 31/10", date(2026, 10, 1), date(2026, 10, 31)),
    ("فواتير من 1/10 ل31/10/2026", date(2026, 10, 1), date(2026, 10, 31)),
    ("فواتير 1/10-31/10", date(2026, 10, 1), date(2026, 10, 31)),
    ("من 25/12/2025 الى 5/1/2026 وارد", date(2025, 12, 25), date(2026, 1, 5)),
    ("من 1/12 إلى 31/12 الوارد", date(2025, 12, 1), date(2025, 12, 31)),
    ("مبيعات من شهر 3 لشهر 6", date(2026, 3, 1), date(2026, 6, 30)),
    ("مستحقات المورد في 2025", date(2025, 1, 1), date(2025, 12, 31)),
    ("الوارد 5/10/2026", date(2026, 10, 5), date(2026, 10, 5)),
    ("الوارد يوم 5/10", date(2026, 10, 5), date(2026, 10, 5)),
    ("وارد امبارح", date(2026, 11, 28), date(2026, 11, 28)),
    ("الطلبات آخر 30 يوم", date(2026, 10, 31), date(2026, 11, 29)),
    ("رصيد بحص 3/4", None, None),                                            # المقاس مش تاريخ
    ("رصيد بحص 3/4 - 3/8", None, None),
])
def test_period(q, d_from, d_to):
    a = A.parse(q, T)
    assert (a.d_from, a.d_to) == (d_from, d_to)


def test_classify_and_names():
    a = A.classify(A.parse("عايز كشف حساب المورد الشامل الجديد شهر 10", T))
    assert a.types == {"supplier"} and "statement" in a.verbs and a.rest == ["شامل", "جديد"]
    a = A.classify(A.parse("ابغى فواتير الفهد حق شهر 9", T))   # صياغة سعودية
    assert a.verbs == {"invoices"} and a.rest == ["فهد"] and a.d_from == date(2026, 9, 1)
    a = A.classify(A.parse("وارد جديد", T))
    assert "new" in a.verbs and a.rest == ["وارد"]
    a = A.classify(A.parse("صرف قطع غيار", T))
    assert a.verbs == {"issue"} and a.raw_kind == "spare" and a.rest == []
    a = A.classify(A.parse("رصيد بحص ٣/٤", T))
    assert a.rest == ["بحص", "3/4"]


def test_rank_typos_and_sizes():
    names = [(1, "الشامل الجديد التجارية"), (2, "مؤسسة الفهد لقطع الغيار"), (3, "بحص 3/4"), (4, "بحص 3/8"), (5, "رولمان بلي 6205")]
    top = lambda q: [o for _, o in A.rank(A.classify(A.parse(q, T)).rest, names)]
    assert top("الشامل")[0] == 1
    assert top("الشاملل الجديد")[0] == 1          # غلطة إملائية
    assert top("للفهد") == [2]
    assert top("بحص 3/4") == [3]                  # المقاس لازم يتطابق بالظبط
    assert top("بحص 3/8") == [4]
    assert top("رولمان 6205") == [5] and top("رولمان 6206") == []


def test_site_and_pages():
    sites = [("NJR", ["نجران", "NJR"]), ("KDM", ["الكدمي", "KDM"]), ("MKH", ["مكة", "MKH"])]
    assert A.find_site(A.parse("رصيد بحص 3/4 بنجران", T).tokens, sites)[0] == "NJR"
    assert A.find_site(A.parse("الوارد فى الكدمى", T).tokens, sites)[0] == "KDM"
    assert A.find_site(A.parse("انتاج مكه", T).tokens, sites)[0] == "MKH"
    assert A.find_site(A.parse("رصيد فلتر", T).tokens, sites)[0] is None
    # موقع اسمه أكتر من كلمة: كلمة واحدة مميزة منه تكفي، والكلمة المشتركة بين موقعين لأ
    two = [("JZ", ["الكدمي جازان", "KDM"]), ("S", ["جنوب الرياض", "SR"]), ("N", ["شمال الرياض", "NR"])]
    assert A.find_site(A.parse("ابغى صرف اسفلت الكدمى شهر 5", T).tokens, two) == ("JZ", ["ابغي", "صرف", "اسفلت"])
    assert A.find_site(A.parse("الوارد جنوب", T).tokens, two)[0] == "S"
    assert A.find_site(A.parse("الوارد الرياض", T).tokens, two)[0] is None
    keys = lambda q: [pg[0] for _, pg, _ in A.match_pages(A.parse(q, T).tokens)]
    assert keys("ميزان المراجعة") == ["trial"]
    assert keys("رصيد الموردين") == ["payables"]   # العبارة الأطول بتشيل «الموردين» اللي جواها
    assert keys("مبيعات الكسارة") == ["crusher_sales"]


# ---------------- الصفحة نفسها والصلاحيات ----------------
@pytest.fixture(scope="module")
def env():
    init_db()
    db = SessionLocal()
    d = date.today().replace(day=1)   # كل الحركات في الشهر الحالي (القيود التلقائية بتبدأ من أول السنة الحالية)
    s1, s2, s3 = Site(code="KRJ", name="الخرج"), Site(code="HAL", name="حائل"), Site(code="WDD", name="وادي الدواسر")
    db.add_all([s1, s2, s3]); db.flush()
    u3 = Unit(site_id=s3.id, name="اسفلت", kind="asphalt")
    db.add(u3)
    u1 = Unit(site_id=s1.id, name="كسارة الخرج", kind="crusher")
    u2 = Unit(site_id=s1.id, name="اسفلت", kind="asphalt")   # اسمها المسجّل «اسفلت» والناس بتقول «خلاطة اسفلت»
    db.add_all([u1, u2, Unit(site_id=s2.id, name="كسارة حائل", kind="crusher")])
    db.add(Item(code="ASK-3", name="سير خلاطة اسفلت تجربة", uom="قطعة"))
    a, b = Item(code="ASK-1", name="فلتر زيت تجربة", uom="قطعة"), Item(code="ASK-2", name="فلتر هواء تجربة", uom="قطعة")
    db.add_all([a, b]); db.flush()
    db.add_all([OpeningBalance(site_id=s1.id, item_id=a.id, qty=7, value=700), OpeningBalance(site_id=s2.id, item_id=a.id, qty=5, value=500)])
    for n in ("مؤسسة الاختبار المتحدة (جدة)", "مؤسسة الاختبار المتحدة (ينبع)", "شركة النور للتوريدات"):
        db.add(Supplier(name=n))
    for site, sup, price in ((s1, "مؤسسة الاختبار المتحدة (جدة)", 1000), (s2, "مؤسسة الاختبار المتحدة (ينبع)", 2000), (s1, "شركة النور للتوريدات", 300)):
        r = Receipt(site_id=site.id, date=d, invoice_no=f"ASK-{price}", supplier=sup)
        r.lines.append(ReceiptLine(item_id=b.id, qty=1, unit_price=price))
        db.add(r)
    db.add(SupplierPayment(pay_no="PAY-ASK-1", date=d, supplier="مؤسسة الاختبار المتحدة (جدة)", amount=500, method="bank"))
    cust = Customer(name="شركة زمرد للمقاولات"); db.add(cust); db.flush()
    inv = SalesInvoice(inv_no="SI-ASK-1", site_id=s1.id, customer_id=cust.id, date=d)
    inv.lines.append(SalesInvoiceLine(description="بحص", uom="طن", qty=10, unit_price=100))
    db.add(inv)
    users = {"mgr": User(email="ask.mgr@example.com", name="مدير", roles="manager", all_sites=True),
             "store": User(email="ask.store@example.com", name="أمين الخرج", roles="storekeeper,requester", sites=[s1]),
             "req": User(email="ask.req@example.com", name="طالب", roles="requester", sites=[s1]),
             "acc": User(email="ask.acc@example.com", name="محاسب", roles="accountant", sites=[s1])}
    db.add_all(users.values())
    db.commit()
    AC.mark_dirty()
    ids = dict(s1=s1.id, s2=s2.id, s3=s3.id, u1=u1.id, u2=u2.id, u3=u3.id, a=a.id, b=b.id, d=d, **{k: u.id for k, u in users.items()})
    db.close()
    return ids


def client(env, who):
    c = TestClient(app)
    assert c.post("/dev-login", data={"uid": env[who]}, follow_redirects=False).status_code == 303
    return c


def ask(c, q, **kw):
    return c.get("/ask", params={"q": q, **kw}, follow_redirects=False)


def test_login_required_and_box_on_pages(env):
    assert TestClient(app).get("/ask?q=x", follow_redirects=False).status_code == 303
    c = client(env, "mgr")
    assert 'action="/ask"' in c.get("/").text
    assert "أمثلة" in ask(c, "").text


def test_supplier_numbers_follow_sites_and_roles(env):
    # المدير (كل المواقع + الحسابات): الفرعين مدموجين + الرصيد المستحق مطابق لصفحة أرصدة الموردين
    r = ask(client(env, "mgr"), "كشف حساب مورد الاختبار المتحدة الشهر ده")
    assert r.status_code == 200 and "المورد: مؤسسة الاختبار المتحدة" in r.text
    assert S.fmt(3450) in r.text and "الرصيد المستحق" in r.text              # 1000 + 2000 + 15%
    db = SessionLocal()
    due = sum(v[2] for p, v in AC.supplier_balances(db, date.today()).items() if "الاختبار المتحدة" in p)
    db.close()
    assert due == pytest.approx(3450 - 500) and S.fmt(due) in r.text
    # أمين مستودع الخرج: فاتورة موقعه بس، ومن غير أرصدة الحسابات
    r = ask(client(env, "store"), "كشف حساب مورد الاختبار المتحدة الشهر ده")
    assert S.fmt(1150) in r.text and S.fmt(3450) not in r.text and "الرصيد المستحق" not in r.text
    # غلطة إملائية + من غير كلمة «مورد»
    assert "المورد: مؤسسة الاختبار المتحدة" in ask(client(env, "store"), "فواتير الاختبارر المتحده").text
    # طالب الصرف مالوش صفحة الموردين: مفيش أرقام
    r = ask(client(env, "req"), "كشف حساب مورد الاختبار المتحدة")
    assert S.fmt(1150) not in r.text and "المورد:" not in r.text
    # المحاسب: من الحسابات (فواتير وسداد ورصيد)
    r = ask(client(env, "acc"), "رصيد مورد النور")
    assert "المورد: شركة النور للتوريدات" in r.text and S.fmt(345) in r.text


def test_item_balance_and_site_scope(env):
    r = ask(client(env, "mgr"), "رصيد فلتر زيت تجربة")
    assert "ASK-1" in r.text and "12 قطعة" in r.text                        # 7 + 5 في الموقعين
    assert "7 قطعة" in ask(client(env, "mgr"), "رصيد فلتر زيت تجربة الخرج").text
    assert "12 قطعة" in ask(client(env, "mgr"), "رصيد ASK-1").text            # بالكود
    r = ask(client(env, "store"), "رصيد فلتر زيت تجربة حائل")                # موقع مش من مواقعه
    assert "غير متاح لك" in r.text and "7 قطعة" in r.text and "12 قطعة" not in r.text


def test_ambiguous_asks_instead_of_guessing(env):
    c = client(env, "mgr")
    r = ask(c, "فلتر تجربة")
    assert "هل تقصد" in r.text and "ASK-1" in r.text and "ASK-2" in r.text
    r = ask(c, "فلتر تجربة", pick=f"item:{env['a']}")
    assert "الصنف: ASK-1" in r.text and "12 قطعة" in r.text


def test_pages_units_and_actions(env):
    d, c = env["d"], client(env, "mgr")
    end = (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    r = ask(c, "كشف حساب كسارة الخرج الشهر ده")
    assert r.status_code == 303 and r.headers["location"] == f"/unit-statement?site={env['s1']}&unit={env['u1']}&from={d}&to={end}"
    assert c.get(r.headers["location"]).status_code == 200
    r = ask(c, "الوارد الخرج الشهر ده")
    assert r.headers["location"] == f"/receipts?site={env['s1']}&date_from={d}&date_to={end}"
    assert ask(c, "ميزان المراجعة").headers["location"] == "/trial-balance"
    assert ask(c, "رصيد الموردين").headers["location"] == "/payables"
    assert ask(c, "استلام مواد خام الخرج").headers["location"] == f"/receipts?site={env['s1']}&cat=raw"   # المدير مش أمين مستودع
    s = client(env, "store")
    assert ask(s, "استلام مواد خام").headers["location"] == "/receipts/new?kind=raw"
    assert ask(s, "صرف قطع غيار").headers["location"] == "/requests/new/spare"
    assert "هل تقصد" in ask(s, "صرف").text                                   # قطع غيار ولا مواد خام؟
    r = ask(s, "ميزان المراجعة")
    assert r.status_code == 200 and "ليس لديك صلاحية" in r.text
    assert "مافهمتش" in ask(s, "صباح الفل").text


def test_unit_by_kind_words(env):
    """«خلاطة اسفلت الخرج» تفتح كشف الوحدة مباشرة حتى لو اسمها المسجّل «اسفلت» وفيه أصناف فيها نفس الكلمات."""
    c = client(env, "mgr")
    for q in ("عايز كشف حساب خلاطة اسفلت الخرج", "كشف حساب الخلاطة الخرج", "صرف خلاطة الاسفلت الخرج"):
        r = ask(c, q)
        assert r.status_code == 303 and r.headers["location"] == f"/unit-statement?site={env['s1']}&unit={env['u2']}", q
    assert ask(c, "كشف حساب الكسارة الخرج").headers["location"] == f"/unit-statement?site={env['s1']}&unit={env['u1']}"
    r = ask(c, "كشف حساب الكسارة")                 # من غير موقع وفيه أكتر من كسارة: يسأل أنهي واحدة
    assert r.status_code == 200 and "هل تقصد" in r.text and "كسارة الخرج" in r.text and "كسارة حائل" in r.text
    assert "ASK-3" in ask(c, "رصيد سير خلاطة اسفلت").text   # الصنف لسه بيتلاقى لما السؤال عنه


def test_free_wording_site_word_and_closest_results(env):
    c = client(env, "mgr")
    p = A.parse("شهر 5")
    r = ask(c, "ابغى صرف اسفلت الدواسر شهر 5")      # كلمة واحدة من اسم الموقع «وادي الدواسر»
    assert r.status_code == 303
    assert r.headers["location"] == f"/unit-statement?site={env['s3']}&unit={env['u3']}&from={p.d_from}&to={p.d_to}"
    r = ask(c, "ابغى صرف اسفلت زحل شهر 5")          # كلمة مش معروفة: يعرض الأقرب بدل «مافهمتش» ومن غير فتح مباشر
    assert r.status_code == 200 and "مافهمتش" not in r.text and "أقرب النتايج" in r.text and "وادي الدواسر" in r.text


def test_customer_only_for_accounts_roles(env):
    r = ask(client(env, "acc"), "رصيد عميل زمرد")
    assert "العميل: شركة زمرد للمقاولات" in r.text and S.fmt(1150) in r.text   # 10 × 100 + 15%
    r = ask(client(env, "store"), "رصيد عميل زمرد")
    assert "العميل:" not in r.text and "ليس لديك صلاحية" in r.text
