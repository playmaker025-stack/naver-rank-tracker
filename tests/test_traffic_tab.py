"""트래픽 탭: 복사본 없이 is_traffic 표시만으로 모아 보는지 검증."""
import re

import pytest
from fastapi.testclient import TestClient

from backend.models import Store, TrackedProduct


@pytest.fixture()
def client(db, monkeypatch):
    import main
    from backend.database import get_db

    def fake_fetch_product_info(url):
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


def _store(db):
    s = Store(name="몰", mall_name="몰", store_url="https://smartstore.naver.com/m")
    db.add(s)
    db.flush()
    return s


def test_traffic_filter_and_add(client, db):
    s = _store(db)
    db.add(TrackedProduct(store_id=s.id, naver_product_id="1", product_name="일반", product_url="u/products/1"))
    db.commit()

    r = client.post("/api/products", json={
        "store_id": s.id, "product_url": "https://smartstore.naver.com/m/products/2",
        "product_name": "트래픽상품", "keywords": ["a"], "is_traffic": True,
    })
    assert r.status_code == 201 and r.json()["is_traffic"] is True

    traffic = client.get("/api/products?traffic=true").json()
    assert [p["product_name"] for p in traffic] == ["트래픽상품"]
    # 전체 목록(원래 스토어 쪽)에도 그대로 남는다
    assert len(client.get("/api/products").json()) == 2


def test_adding_existing_product_to_traffic_does_not_duplicate(client, db):
    s = _store(db)
    db.add(TrackedProduct(store_id=s.id, naver_product_id="5", product_name="기존", product_url="u/products/5"))
    db.commit()

    r = client.post("/api/products", json={
        "store_id": s.id, "product_url": "https://smartstore.naver.com/m/products/5", "is_traffic": True,
    })
    assert r.status_code == 201
    assert db.query(TrackedProduct).count() == 1
    assert r.json()["is_traffic"] is True


def test_remove_from_traffic_keeps_product(client, db):
    s = _store(db)
    p = TrackedProduct(store_id=s.id, naver_product_id="7", product_name="x", product_url="u/products/7", is_traffic=True)
    db.add(p)
    db.commit()

    r = client.patch(f"/api/products/{p.id}/traffic", json={"is_traffic": False})
    assert r.status_code == 200 and r.json()["is_traffic"] is False
    assert client.get("/api/products?traffic=true").json() == []
    assert len(client.get("/api/products").json()) == 1
