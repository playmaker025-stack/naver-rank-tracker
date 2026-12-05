from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.collector import fetch_product_info
from backend.database import get_db
from backend.models import ProductKeyword, Store, TrackedProduct

router = APIRouter(prefix="/products", tags=["products"])


class ProductAdd(BaseModel):
    store_id: int
    product_url: str
    product_name: str = ""  # 빈 문자열이면 API로 자동 조회
    keywords: list[str] = []  # 추적할 키워드 — 사용자가 직접 입력
    is_traffic: bool = False  # 트래픽 탭에서 추가하면 True


class ProductOut(BaseModel):
    id: int
    store_id: int
    store_name: str
    naver_product_id: str
    product_name: str
    product_url: str
    is_active: bool
    is_traffic: bool = False
    keywords: list[str]

    model_config = {"from_attributes": True}


@router.get("", response_model=list[ProductOut])
def list_products(store_id: int | None = None, traffic: bool | None = None, db: Session = Depends(get_db)):
    q = db.query(TrackedProduct)
    if store_id:
        q = q.filter(TrackedProduct.store_id == store_id)
    if traffic is not None:
        q = q.filter(TrackedProduct.is_traffic == traffic)
    products = q.all()
    return [
        ProductOut(
            id=p.id,
            store_id=p.store_id,
            store_name=p.store.name,
            naver_product_id=p.naver_product_id,
            product_name=p.product_name,
            product_url=p.product_url,
            is_active=p.is_active,
            is_traffic=p.is_traffic,
            keywords=[pk.keyword for pk in p.keywords],
        )
        for p in products
    ]


@router.post("", response_model=ProductOut, status_code=201)
def add_product(body: ProductAdd, db: Session = Depends(get_db)):
    store = db.get(Store, body.store_id)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")

    info = fetch_product_info(body.product_url)
    if not info:
        raise HTTPException(status_code=400, detail="상품 URL에서 productId를 추출할 수 없습니다.")

    product_name = body.product_name or info.get("product_name") or ""
    naver_product_id = info["naver_product_id"]

    existing = (
        db.query(TrackedProduct)
        .filter(
            TrackedProduct.store_id == body.store_id,
            TrackedProduct.naver_product_id == naver_product_id,
        )
        .first()
    )
    if existing:
        existing.is_active = True
        if body.is_traffic:
            # 이미 추적 중인 상품을 트래픽 탭에서 다시 넣으면 표시만 단다 (중복 생성 X)
            existing.is_traffic = True
        existing_kws = {pk.keyword for pk in existing.keywords}
        for kw in body.keywords:
            kw = kw.strip()
            if kw and kw not in existing_kws:
                existing_kws.add(kw)
                db.add(ProductKeyword(product_id=existing.id, keyword=kw))
        db.commit()
        db.refresh(existing)
        return ProductOut(
            id=existing.id,
            store_id=existing.store_id,
            store_name=store.name,
            naver_product_id=existing.naver_product_id,
            product_name=existing.product_name,
            product_url=existing.product_url,
            is_active=existing.is_active,
            is_traffic=existing.is_traffic,
            keywords=[pk.keyword for pk in existing.keywords],
        )

    product = TrackedProduct(
        store_id=body.store_id,
        naver_product_id=naver_product_id,
        product_name=product_name,
        # 감지 기준값은 네이버에서 받은 제목만. 사용자가 입력한 표시명을 넣으면
        # 첫 수집에서 '표시명 → 실제 제목'이 가짜 제목 변경으로 기록된다.
        naver_title=info.get("product_name") or None,
        product_url=info.get("product_url", body.product_url),
        is_traffic=body.is_traffic,
    )
    db.add(product)
    db.flush()

    seen: set[str] = set()
    for kw in body.keywords:
        kw = kw.strip()
        if kw and kw not in seen:
            seen.add(kw)
            db.add(ProductKeyword(product_id=product.id, keyword=kw))

    db.commit()
    db.refresh(product)
    return ProductOut(
        id=product.id,
        store_id=product.store_id,
        store_name=store.name,
        naver_product_id=product.naver_product_id,
        product_name=product.product_name,
        product_url=product.product_url,
        is_active=product.is_active,
        is_traffic=product.is_traffic,
        keywords=[pk.keyword for pk in product.keywords],
    )


class ProductNameUpdate(BaseModel):
    product_name: str


@router.patch("/{product_id}/name", response_model=ProductOut)
def update_product_name(product_id: int, body: ProductNameUpdate, db: Session = Depends(get_db)):
    """앱 표시용 이름만 바꾼다.

    제목 변경 이력은 **네이버 스토어에서 실제로 바뀐 제목**만 담는다. 예전엔 여기서도
    이력을 남겨, 앱에서 '(트래픽)'을 붙인 것이 순위 추이에 제목 변경으로 떴다.
    naver_title(변경 감지 기준값)도 건드리지 않는다.
    """
    product = db.get(TrackedProduct, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    product.product_name = body.product_name.strip()
    db.commit()
    db.refresh(product)
    return ProductOut(
        id=product.id,
        store_id=product.store_id,
        store_name=product.store.name,
        naver_product_id=product.naver_product_id,
        product_name=product.product_name,
        product_url=product.product_url,
        is_active=product.is_active,
        is_traffic=product.is_traffic,
        keywords=[pk.keyword for pk in product.keywords],
    )


class ProductUrlUpdate(BaseModel):
    product_url: str
    clear_history: bool = False


class ProductUrlUpdateOut(BaseModel):
    """URL 수정 결과. 상품 ID가 바뀌었는지와 이력 처리 결과를 함께 알려준다."""
    product: ProductOut
    naver_product_id_changed: bool
    old_naver_product_id: str
    new_naver_product_id: str
    history_rows_cleared: int
    history_rows_kept: int


@router.patch("/{product_id}/url", response_model=ProductUrlUpdateOut)
def update_product_url(product_id: int, body: ProductUrlUpdate, db: Session = Depends(get_db)):
    """상품 URL을 수정한다. 등록할 때 URL을 잘못 넣은 경우를 되살리기 위한 것.

    URL은 단순 표시용이 아니라 **naver_product_id를 결정**한다. 순위 수집은 이 ID로
    매칭하므로 URL만 바꾸고 ID를 그대로 두면 계속 엉뚱한 상품을 추적한다. 그래서
    여기서 ID를 반드시 다시 추출한다.

    ID가 바뀌면 그동안 쌓인 순위 이력은 '다른 상품의 기록'이 된다. 지울지 말지는
    호출부가 clear_history로 정한다 — 기본은 보존이다(이력을 조용히 날리지 않는다).
    """
    from backend.models import ProductPageMetrics, ProductRankHistory, ProductTagHistory, ProductTitleHistory

    product = db.get(TrackedProduct, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    new_url = body.product_url.strip()
    if not new_url:
        raise HTTPException(status_code=400, detail="URL이 비어 있습니다.")

    info = fetch_product_info(new_url)
    if not info or not info.get("naver_product_id"):
        raise HTTPException(
            status_code=400,
            detail="상품 URL에서 productId를 추출할 수 없습니다. "
                   "smartstore.naver.com/.../products/{숫자} 형태인지 확인해 주세요.",
        )

    old_id = product.naver_product_id
    new_id = info["naver_product_id"]
    changed = new_id != old_id

    if changed:
        # 같은 스토어에 같은 상품이 이미 등록돼 있으면 중복이 된다.
        duplicate = (
            db.query(TrackedProduct)
            .filter(
                TrackedProduct.store_id == product.store_id,
                TrackedProduct.naver_product_id == new_id,
                TrackedProduct.id != product.id,
            )
            .first()
        )
        if duplicate:
            raise HTTPException(
                status_code=409,
                detail=f"이 스토어에 같은 상품(ID {new_id})이 이미 등록돼 있습니다 "
                       f"(상품 '{duplicate.product_name}').",
            )

    def _history_queries():
        return [
            db.query(ProductRankHistory).filter(ProductRankHistory.product_id == product.id),
            db.query(ProductTitleHistory).filter(ProductTitleHistory.product_id == product.id),
            db.query(ProductTagHistory).filter(ProductTagHistory.product_id == product.id),
            db.query(ProductPageMetrics).filter(ProductPageMetrics.product_id == product.id),
        ]

    cleared = 0
    kept = 0
    if body.clear_history:
        # clear_history는 ID 변경 여부와 무관하게 처리한다.
        # UI가 '먼저 보존으로 보내 영향 범위를 받고, 사용자가 동의하면 같은 URL로
        # 다시 보내 정리하는' 2단계로 동작하는데, 두 번째 호출 시점에는 이미 ID가
        # 새 값이라 changed=False다. 이걸 조건으로 묶으면 아무것도 지워지지 않는다.
        for q in _history_queries():
            cleared += q.delete(synchronize_session=False)
    elif changed:
        kept = sum(q.count() for q in _history_queries())

    product.product_url = info.get("product_url") or new_url
    product.naver_product_id = new_id
    if changed:
        # 제목 변경 감지 기준값은 이전 상품 것이므로 버린다. 다음 수집에서 다시 채워진다.
        product.naver_title = info.get("product_name") or None
        fetched_name = (info.get("product_name") or "").strip()
        if fetched_name:
            product.product_name = fetched_name

    db.commit()
    db.refresh(product)
    return ProductUrlUpdateOut(
        product=ProductOut(
            id=product.id,
            store_id=product.store_id,
            store_name=product.store.name,
            naver_product_id=product.naver_product_id,
            product_name=product.product_name,
            product_url=product.product_url,
            is_active=product.is_active,
            is_traffic=product.is_traffic,
            keywords=[pk.keyword for pk in product.keywords],
        ),
        naver_product_id_changed=changed,
        old_naver_product_id=old_id,
        new_naver_product_id=new_id,
        history_rows_cleared=cleared,
        history_rows_kept=kept,
    )


class ProductTrafficUpdate(BaseModel):
    is_traffic: bool


@router.patch("/{product_id}/traffic", response_model=ProductOut)
def set_product_traffic(product_id: int, body: ProductTrafficUpdate, db: Session = Depends(get_db)):
    """트래픽 탭 소속 여부만 바꾼다. 상품·키워드·순위 이력은 건드리지 않는다."""
    product = db.get(TrackedProduct, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    product.is_traffic = body.is_traffic
    db.commit()
    db.refresh(product)
    return ProductOut(
        id=product.id,
        store_id=product.store_id,
        store_name=product.store.name,
        naver_product_id=product.naver_product_id,
        product_name=product.product_name,
        product_url=product.product_url,
        is_active=product.is_active,
        is_traffic=product.is_traffic,
        keywords=[pk.keyword for pk in product.keywords],
    )


@router.patch("/{product_id}/toggle", response_model=ProductOut)
def toggle_product(product_id: int, db: Session = Depends(get_db)):
    product = db.get(TrackedProduct, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    product.is_active = not product.is_active
    db.commit()
    db.refresh(product)
    return ProductOut(
        id=product.id,
        store_id=product.store_id,
        store_name=product.store.name,
        naver_product_id=product.naver_product_id,
        product_name=product.product_name,
        product_url=product.product_url,
        is_active=product.is_active,
        is_traffic=product.is_traffic,
        keywords=[pk.keyword for pk in product.keywords],
    )


@router.delete("/{product_id}", status_code=204)
def delete_product(product_id: int, db: Session = Depends(get_db)):
    product = db.get(TrackedProduct, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    db.delete(product)
    db.commit()


@router.put("/{product_id}/keywords")
def update_product_keywords(product_id: int, keywords: list[str], db: Session = Depends(get_db)):
    product = db.get(TrackedProduct, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    for pk in product.keywords:
        db.delete(pk)
    db.flush()

    for kw in keywords:
        db.add(ProductKeyword(product_id=product_id, keyword=kw.strip()))

    db.commit()
    return {"keywords": keywords}
