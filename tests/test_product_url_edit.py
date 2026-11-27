"""상품 URL 수정 + 스토어 삭제 가드 API 테스트.

URL은 표시용이 아니라 naver_product_id를 결정하는 값이다. 등록 때 URL을 잘못
넣으면 엉뚱한 상품을 추적하게 되는데, 예전엔 제목만 수정할 수 있고 URL을 고칠
방법이 없었다.
"""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from backend.models import (
    ProductPageMetrics,
    ProductRankHistory,
    ProductTagHistory,
    ProductTitleHistory,
    Store,
    TrackedProduct,
)

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def client(db, monkeypatch):
    """앱을 테스트 DB 세션에 붙인다. 커머스 API 조회는 대역으로 막는다."""
    import main
    from backend.database import get_db

    # fetch_product_info는 URL에서 ID를 뽑고 커머스 API로 상품명을 조회한다.
    # 네트워크를 타지 않도록 ID 추출만 하는 가짜로 바꾼다.
    def fake_fetch_product_info(url):
        import re
        m = re.search(r"/products/(\d+)", url or "")
        if not m:
            return None
        return {"naver_product_id": m.group(1), "product_name": "", "product_url": url}

    monkeypatch.setattr("backend.routers.products.fetch_product_info", fake_fetch_product_info)
    main.app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.clear()


def _seed(db, pid="111"):
    store = Store(name="테스트", mall_name="테스트", store_url="https://smartstore.naver.com/t")
    db.add(store)
    db.flush()
    product = TrackedProduct(
        store_id=store.id,
        naver_product_id=pid,
        product_name="상품",
        product_url=f"https://smartstore.naver.com/t/products/{pid}",
    )
    db.add(product)
    db.flush()
    db.add(ProductRankHistory(product_id=product.id, keyword="전자담배", rank=5, collected_at=NOW))
    db.add(ProductRankHistory(product_id=product.id, keyword="전자담배", rank=6, collected_at=NOW))
    db.add(ProductTitleHistory(product_id=product.id, old_title="A", new_title="B", changed_at=NOW))
    db.add(ProductTagHistory(product_id=product.id, old_tags="a", new_tags="b", changed_at=NOW))
    db.add(ProductPageMetrics(product_id=product.id, collected_at=NOW, review_count=3))
    db.commit()
    return store, product


def _history_total(db, product_id):
    return (
        db.query(ProductRankHistory).filter_by(product_id=product_id).count()
        + db.query(ProductTitleHistory).filter_by(product_id=product_id).count()
        + db.query(ProductTagHistory).filter_by(product_id=product_id).count()
        + db.query(ProductPageMetrics).filter_by(product_id=product_id).count()
    )


# --------------------------------------------------------------- URL 수정

def test_url_edit_reextracts_product_id(client, db):
    """URL만 바꾸고 ID를 그대로 두면 계속 엉뚱한 상품을 추적한다."""
    store, product = _seed(db, "111")

    r = client.patch(f"/api/products/{product.id}/url",
                     json={"product_url": "https://smartstore.naver.com/t/products/999"})

    assert r.status_code == 200
    body = r.json()
    assert body["naver_product_id_changed"] is True
    assert body["old_naver_product_id"] == "111"
    assert body["new_naver_product_id"] == "999"
    assert body["product"]["naver_product_id"] == "999"
    assert body["product"]["product_url"].endswith("/products/999")


def test_url_edit_keeps_history_by_default(client, db):
    """이력을 조용히 날리지 않는다 — 기본은 보존이고, 몇 건인지 알려준다."""
    store, product = _seed(db, "111")
    before = _history_total(db, product.id)
    assert before == 5

    r = client.patch(f"/api/products/{product.id}/url",
                     json={"product_url": "https://smartstore.naver.com/t/products/999"})

    assert r.json()["history_rows_kept"] == before
    assert r.json()["history_rows_cleared"] == 0
    assert _history_total(db, product.id) == before


def test_clear_history_works_on_second_call(client, db):
    """UI의 2단계 흐름 회귀 테스트.

    1차: 보존으로 보내 영향 범위를 받는다 → 이때 ID가 이미 새 값이 된다.
    2차: 사용자가 동의하면 같은 URL로 clear_history=true 를 보낸다.
    clear_history 처리를 'ID가 바뀐 경우'로 묶어두면 2차에서 changed=False라
    아무것도 지워지지 않는다 — 실제로 그렇게 짰다가 잡은 버그다.
    """
    store, product = _seed(db, "111")
    new_url = "https://smartstore.naver.com/t/products/999"

    first = client.patch(f"/api/products/{product.id}/url", json={"product_url": new_url})
    assert first.json()["history_rows_kept"] == 5

    second = client.patch(f"/api/products/{product.id}/url",
                          json={"product_url": new_url, "clear_history": True})

    assert second.status_code == 200
    assert second.json()["history_rows_cleared"] == 5
    assert _history_total(db, product.id) == 0


def test_same_url_reports_no_change(client, db):
    store, product = _seed(db, "111")
    same = product.product_url

    r = client.patch(f"/api/products/{product.id}/url", json={"product_url": same})

    body = r.json()
    assert body["naver_product_id_changed"] is False
    assert body["history_rows_kept"] == 0
    assert _history_total(db, product.id) == 5


def test_unparseable_url_is_rejected(client, db):
    store, product = _seed(db, "111")

    r = client.patch(f"/api/products/{product.id}/url",
                     json={"product_url": "https://example.com/not-a-product"})

    assert r.status_code == 400
    assert "productId" in r.json()["detail"]
    # 실패했으면 아무것도 바뀌지 않아야 한다
    db.refresh(product)
    assert product.naver_product_id == "111"


def test_blank_url_is_rejected(client, db):
    store, product = _seed(db, "111")
    r = client.patch(f"/api/products/{product.id}/url", json={"product_url": "   "})
    assert r.status_code == 400


def test_duplicate_product_in_same_store_is_rejected(client, db):
    """같은 스토어에 같은 상품이 두 번 등록되면 안 된다."""
    store, product = _seed(db, "111")
    other = TrackedProduct(
        store_id=store.id, naver_product_id="999", product_name="다른상품",
        product_url="https://smartstore.naver.com/t/products/999",
    )
    db.add(other)
    db.commit()

    r = client.patch(f"/api/products/{product.id}/url",
                     json={"product_url": "https://smartstore.naver.com/t/products/999"})

    assert r.status_code == 409
    assert "이미 등록" in r.json()["detail"]
    db.refresh(product)
    assert product.naver_product_id == "111"


def test_missing_product_returns_404(client, db):
    r = client.patch("/api/products/99999/url",
                     json={"product_url": "https://smartstore.naver.com/t/products/1"})
    assert r.status_code == 404


# --------------------------------------------------------------- 스토어 삭제 가드

def test_delete_store_with_products_requires_cascade(client, db):
    """상품이 있으면 실수로 지우지 못하게 막고, 무엇이 사라지는지 숫자로 알려준다."""
    store, product = _seed(db, "111")

    r = client.delete(f"/api/stores/{store.id}")

    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["impact"]["products"] == 1
    assert detail["impact"]["rank_history"] == 2
    assert db.query(Store).filter_by(id=store.id).first() is not None


def test_delete_store_with_cascade_succeeds(client, db):
    store, product = _seed(db, "111")
    pid = product.id

    r = client.delete(f"/api/stores/{store.id}?cascade=true")

    assert r.status_code == 204
    assert db.query(Store).filter_by(id=store.id).first() is None
    assert db.query(TrackedProduct).filter_by(id=pid).first() is None
    assert _history_total(db, pid) == 0


def test_delete_empty_store_needs_no_cascade(client, db):
    store = Store(name="빈스토어", mall_name="빈스토어", store_url="https://smartstore.naver.com/e")
    db.add(store)
    db.commit()

    r = client.delete(f"/api/stores/{store.id}")

    assert r.status_code == 204
    assert db.query(Store).filter_by(id=store.id).first() is None


def test_delete_impact_preview(client, db):
    store, product = _seed(db, "111")

    r = client.get(f"/api/stores/{store.id}/delete-impact")

    assert r.status_code == 200
    body = r.json()
    assert body["store_name"] == "테스트"
    assert body["impact"]["products"] == 1
    assert body["impact"]["title_history"] == 1
    # 미리보기는 아무것도 지우지 않는다
    assert db.query(Store).filter_by(id=store.id).first() is not None
