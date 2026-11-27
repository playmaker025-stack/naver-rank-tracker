"""스토어·상품 삭제 시 FK 정리 테스트.

재현하려는 버그:
- 스토어 삭제가 조용히 실패한다. Store.products 관계에 cascade가 없어서 SQLAlchemy가
  자식 상품의 store_id를 NULL로 바꾸려 하는데, 그 컬럼은 nullable=False라 커밋에서
  IntegrityError가 난다. 운영의 네 스토어 모두 상품을 갖고 있어 하나도 지워지지 않는다.
- 상품 삭제도 같은 이유로 실패할 수 있다. product_title_history / product_tag_history /
  product_page_metrics 세 테이블은 tracked_products를 참조하면서 관계·cascade가 없다.
  (keywords / rank_history 는 cascade가 걸려 있어 괜찮다)
"""
from datetime import datetime, timezone

from backend.models import (
    ProductKeyword,
    ProductPageMetrics,
    ProductRankHistory,
    ProductTagHistory,
    ProductTitleHistory,
    Store,
    TrackedProduct,
)

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)


def _store(db, name="테스트스토어"):
    s = Store(name=name, mall_name=name, store_url=f"https://smartstore.naver.com/{name}")
    db.add(s)
    db.flush()
    return s


def _product(db, store, pid="1"):
    p = TrackedProduct(
        store_id=store.id,
        naver_product_id=pid,
        product_name=f"상품{pid}",
        product_url=f"https://smartstore.naver.com/main/products/{pid}",
    )
    db.add(p)
    db.flush()
    return p


def _full_history(db, product):
    """상품에 딸리는 모든 자식 레코드를 한 벌 만든다."""
    db.add(ProductKeyword(product_id=product.id, keyword="전자담배"))
    db.add(ProductRankHistory(product_id=product.id, keyword="전자담배", rank=3, collected_at=NOW))
    db.add(ProductTitleHistory(product_id=product.id, old_title="옛제목", new_title="새제목", changed_at=NOW))
    db.add(ProductTagHistory(product_id=product.id, old_tags="a,b", new_tags="a,c", changed_at=NOW))
    db.add(ProductPageMetrics(product_id=product.id, collected_at=NOW, review_count=12, rating=4.5))
    db.flush()


# --------------------------------------------------------------- 상품 삭제

def test_delete_product_removes_all_child_rows(db):
    """상품을 지우면 제목·태그 이력과 페이지 지표까지 함께 지워져야 한다."""
    store = _store(db)
    product = _product(db, store)
    _full_history(db, product)
    db.commit()
    pid = product.id

    db.delete(product)
    db.commit()

    assert db.query(TrackedProduct).filter_by(id=pid).first() is None
    assert db.query(ProductKeyword).filter_by(product_id=pid).count() == 0
    assert db.query(ProductRankHistory).filter_by(product_id=pid).count() == 0
    assert db.query(ProductTitleHistory).filter_by(product_id=pid).count() == 0
    assert db.query(ProductTagHistory).filter_by(product_id=pid).count() == 0
    assert db.query(ProductPageMetrics).filter_by(product_id=pid).count() == 0


# --------------------------------------------------------------- 스토어 삭제

def test_delete_empty_store_works(db):
    """상품이 없는 스토어는 원래도 지워졌다 — 회귀 방지용."""
    store = _store(db, "빈스토어")
    db.commit()
    sid = store.id

    db.delete(store)
    db.commit()

    assert db.query(Store).filter_by(id=sid).first() is None


def test_delete_store_with_products_cascades(db):
    """상품이 딸린 스토어도 지워져야 한다 — 이게 사용자가 겪은 '삭제가 안 되는' 증상."""
    store = _store(db, "상품있는스토어")
    p1 = _product(db, store, "1")
    p2 = _product(db, store, "2")
    _full_history(db, p1)
    _full_history(db, p2)
    db.commit()
    sid, pids = store.id, [p1.id, p2.id]

    db.delete(store)
    db.commit()

    assert db.query(Store).filter_by(id=sid).first() is None
    assert db.query(TrackedProduct).filter(TrackedProduct.store_id == sid).count() == 0
    for pid in pids:
        assert db.query(ProductRankHistory).filter_by(product_id=pid).count() == 0
        assert db.query(ProductTitleHistory).filter_by(product_id=pid).count() == 0
        assert db.query(ProductTagHistory).filter_by(product_id=pid).count() == 0
        assert db.query(ProductPageMetrics).filter_by(product_id=pid).count() == 0


def test_other_stores_untouched_by_delete(db):
    """한 스토어를 지울 때 다른 스토어 상품이 휩쓸리면 안 된다."""
    victim = _store(db, "지울스토어")
    keeper = _store(db, "남길스토어")
    _full_history(db, _product(db, victim, "1"))
    kept = _product(db, keeper, "2")
    _full_history(db, kept)
    db.commit()
    kept_id = kept.id

    db.delete(victim)
    db.commit()

    assert db.query(TrackedProduct).filter_by(id=kept_id).first() is not None
    assert db.query(ProductTitleHistory).filter_by(product_id=kept_id).count() == 1
    assert db.query(ProductPageMetrics).filter_by(product_id=kept_id).count() == 1
