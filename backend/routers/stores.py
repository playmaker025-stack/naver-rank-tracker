from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import Store

router = APIRouter(prefix="/stores", tags=["stores"])


class StoreCreate(BaseModel):
    name: str
    mall_name: str
    store_url: str
    telegram_chat_id: str | None = None
    telegram_token_key: str | None = None


class StoreOut(BaseModel):
    id: int
    name: str
    mall_name: str
    store_url: str
    telegram_chat_id: str | None = None
    telegram_token_key: str | None = None
    commerce_id_key: str | None = None
    commerce_secret_key: str | None = None

    model_config = {"from_attributes": True}


class StoreTelegramUpdate(BaseModel):
    telegram_chat_id: str | None = None
    telegram_token_key: str | None = None


class StoreCommerceUpdate(BaseModel):
    """커머스 API 자격증명의 env 변수명. 값 자체가 아니라 변수명만 저장한다."""
    commerce_id_key: str | None = None
    commerce_secret_key: str | None = None


class StoreInfoUpdate(BaseModel):
    name: str | None = None
    mall_name: str | None = None
    store_url: str | None = None


@router.get("", response_model=list[StoreOut])
def list_stores(db: Session = Depends(get_db)):
    return db.query(Store).all()


@router.post("", response_model=StoreOut, status_code=201)
def create_store(body: StoreCreate, db: Session = Depends(get_db)):
    store = Store(**body.model_dump())
    db.add(store)
    db.commit()
    db.refresh(store)
    return store


@router.patch("/{store_id}", response_model=StoreOut)
def update_store_info(store_id: int, body: StoreInfoUpdate, db: Session = Depends(get_db)):
    store = db.get(Store, store_id)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    if body.name is not None:
        store.name = body.name
    if body.mall_name is not None:
        store.mall_name = body.mall_name
    if body.store_url is not None:
        store.store_url = body.store_url
    db.commit()
    db.refresh(store)
    return store


@router.patch("/{store_id}/telegram", response_model=StoreOut)
def update_store_telegram(store_id: int, body: StoreTelegramUpdate, db: Session = Depends(get_db)):
    store = db.get(Store, store_id)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    store.telegram_chat_id = body.telegram_chat_id or None
    store.telegram_token_key = body.telegram_token_key or None
    db.commit()
    db.refresh(store)
    return store


@router.patch("/{store_id}/commerce", response_model=StoreOut)
def update_store_commerce(store_id: int, body: StoreCommerceUpdate, db: Session = Depends(get_db)):
    """스토어가 쓸 커머스 API 자격증명의 env 변수명을 지정한다.
    비워두면 기본값(NAVER_COMMERCE_CLIENT_ID/SECRET)을 쓴다."""
    store = db.get(Store, store_id)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    store.commerce_id_key = body.commerce_id_key or None
    store.commerce_secret_key = body.commerce_secret_key or None
    db.commit()
    db.refresh(store)
    return store


def _store_delete_impact(db: Session, store_id: int) -> dict:
    """스토어를 지우면 함께 사라지는 행 수를 센다."""
    from backend.models import (
        ProductPageMetrics,
        ProductRankHistory,
        ProductTagHistory,
        ProductTitleHistory,
        TrackedProduct,
    )

    product_ids = [
        pid for (pid,) in db.query(TrackedProduct.id).filter(TrackedProduct.store_id == store_id).all()
    ]
    if not product_ids:
        return {"products": 0, "rank_history": 0, "title_history": 0,
                "tag_history": 0, "page_metrics": 0}

    def _count(model):
        return db.query(model).filter(model.product_id.in_(product_ids)).count()

    return {
        "products": len(product_ids),
        "rank_history": _count(ProductRankHistory),
        "title_history": _count(ProductTitleHistory),
        "tag_history": _count(ProductTagHistory),
        "page_metrics": _count(ProductPageMetrics),
    }


@router.get("/{store_id}/delete-impact")
def store_delete_impact(store_id: int, db: Session = Depends(get_db)):
    """삭제 전에 영향 범위를 미리 보여준다 (UI 확인창용)."""
    store = db.get(Store, store_id)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    return {"store_id": store_id, "store_name": store.name,
            "impact": _store_delete_impact(db, store_id)}


@router.delete("/{store_id}", status_code=204)
def delete_store(store_id: int, cascade: bool = False, db: Session = Depends(get_db)):
    """스토어 삭제. 상품이 딸려 있으면 cascade=true 를 명시해야 지운다.

    예전에는 상품이 있는 스토어를 지우려 하면 FK 때문에 IntegrityError가 나서
    **아무것도 지워지지 않았다** (Store.products 에 cascade가 없어 자식 상품의
    store_id를 NULL로 바꾸려 했고, 그 컬럼은 nullable=False다). 모델에 cascade를
    걸어 삭제 자체는 되게 했지만, 그러면 상품과 그동안의 순위 이력이 전부 함께
    사라진다 — 되돌릴 수 없으므로 명시적 확인을 요구한다.
    """
    store = db.get(Store, store_id)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")

    impact = _store_delete_impact(db, store_id)
    if impact["products"] and not cascade:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "이 스토어에 상품이 등록돼 있습니다. "
                           "삭제하면 상품과 순위 이력이 모두 사라집니다.",
                "store_name": store.name,
                "impact": impact,
                "hint": "되돌릴 수 없습니다. 계속하려면 cascade=true 로 다시 요청하세요.",
            },
        )

    db.delete(store)
    db.commit()
