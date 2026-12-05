"""제목 변경 이력은 네이버에서 실제로 바뀐 제목만 담아야 한다.

앱에서 표시명에 '(트래픽)'을 붙인 것이 순위 추이에 제목 변경으로 떴던 문제.
"""
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from backend.models import ProductRankHistory, ProductTitleHistory, Store, TrackedProduct

T0 = datetime(2026, 11, 1, 1, 0, 0)


def _product(db, naver_title="네이버 실제 제목"):
    s = Store(name="몰", mall_name="몰", store_url="https://smartstore.naver.com/m")
    db.add(s)
    db.flush()
    p = TrackedProduct(store_id=s.id, naver_product_id="1", product_name="표시명",
                       naver_title=naver_title, product_url="https://smartstore.naver.com/m/products/1")
    db.add(p)
    db.commit()
    return p


def test_app_rename_is_not_a_title_change(db):
    import main
    from backend.database import get_db

    p = _product(db)
    main.app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(main.app) as c:
            r = c.patch(f"/api/products/{p.id}/name", json={"product_name": "표시명(트래픽)"})
    finally:
        main.app.dependency_overrides.clear()
    assert r.status_code == 200
    assert db.query(ProductTitleHistory).count() == 0
    db.refresh(p)
    assert p.naver_title == "네이버 실제 제목"  # 감지 기준값은 그대로


def test_collector_ignores_display_name_when_no_baseline(db):
    from backend.collector import record_title_and_tag_changes

    p = _product(db, naver_title=None)
    db.add(ProductRankHistory(product_id=p.id, keyword="k", rank=3, collected_at=T0))
    db.commit()
    record_title_and_tag_changes(db, p, T0 + timedelta(days=1), None, None, None, "네이버 실제 제목")
    db.commit()
    assert db.query(ProductTitleHistory).count() == 0
    assert p.naver_title == "네이버 실제 제목"


def test_collector_records_real_naver_change(db):
    from backend.collector import record_title_and_tag_changes

    p = _product(db)
    p.product_name = "표시명(트래픽)"
    record_title_and_tag_changes(db, p, T0, None, None, None, "네이버 새 제목")
    db.commit()
    rows = db.query(ProductTitleHistory).all()
    assert [(r.old_title, r.new_title) for r in rows] == [("네이버 실제 제목", "네이버 새 제목")]


def test_purge_removes_only_app_made_rows(db, monkeypatch):
    import main

    p = _product(db)
    t1, t2 = T0, T0 + timedelta(days=1)
    db.add_all([
        ProductRankHistory(product_id=p.id, keyword="k", rank=3, collected_at=t1),
        ProductRankHistory(product_id=p.id, keyword="k", rank=2, collected_at=t2),
        # 첫 수집 회차: 표시명 → 실제 제목 (가짜)
        ProductTitleHistory(product_id=p.id, old_title="표시명", new_title="A", changed_at=t1),
        # 정상 수집 회차의 실제 변경 (유지)
        ProductTitleHistory(product_id=p.id, old_title="A", new_title="B", changed_at=t2),
        # 수집 시각이 아닌 앱 수정 (가짜)
        ProductTitleHistory(product_id=p.id, old_title="B", new_title="B(트래픽)",
                            changed_at=t2 + timedelta(hours=3, seconds=7)),
    ])
    db.commit()
    monkeypatch.setattr("backend.database.SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    main._purge_app_made_title_history()
    left = [(r.old_title, r.new_title) for r in db.query(ProductTitleHistory).all()]
    assert left == [("A", "B")]
