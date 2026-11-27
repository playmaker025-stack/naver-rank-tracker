import re
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import desc
from sqlalchemy.orm import Session

from backend.collector import (
    collect_all,
    _search_keyword,
    _item_matches_product,
    search_keyword_with_error,
    SEARCH_DISPLAY,
)
from backend.database import get_db
from backend.telegram import send_rank_alert, send_collection_summary
from backend.models import KeywordTop10History, ProductRankHistory, ProductTitleHistory, Store, TrackedProduct, WatchKeyword

router = APIRouter(prefix="/rankings", tags=["rankings"])


class ProductRankOut(BaseModel):
    product_id: int
    product_name: str
    store_name: str
    keyword: str
    rank: int | None
    prev_rank: int | None
    collected_at: str


class KeywordTop10Out(BaseModel):
    keyword: str
    rank: int
    product_name: str
    mall_name: str
    product_url: str
    price: int | None
    collected_at: str
    prev_rank: int | None = None
    prev_price: int | None = None
    our_store_name: str | None = None


@router.get("/products", response_model=list[ProductRankOut])
def get_product_rankings(db: Session = Depends(get_db)):
    products = db.query(TrackedProduct).filter(TrackedProduct.is_active == True).all()  # noqa: E712
    if not products:
        return []
    product_ids = [p.id for p in products]

    # 상품×키워드 조합마다 개별 쿼리 대신 한 번에 조회 후 그룹당 최신 2건만 추림 (N+1 방지)
    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    rows = (
        db.query(ProductRankHistory)
        .filter(ProductRankHistory.product_id.in_(product_ids), ProductRankHistory.collected_at >= cutoff)
        .order_by(desc(ProductRankHistory.collected_at))
        .all()
    )
    latest_by_key: dict[tuple[int, str], list[ProductRankHistory]] = {}
    for r in rows:
        bucket = latest_by_key.setdefault((r.product_id, r.keyword), [])
        if len(bucket) < 2:
            bucket.append(r)

    result = []
    for product in products:
        for pk in product.keywords:
            bucket = latest_by_key.get((product.id, pk.keyword))
            if not bucket:
                continue
            curr = bucket[0]
            prev_rank = bucket[1].rank if len(bucket) > 1 else None
            result.append(
                ProductRankOut(
                    product_id=product.id,
                    product_name=product.product_name,
                    store_name=product.store.name,
                    keyword=pk.keyword,
                    rank=curr.rank,
                    prev_rank=prev_rank,
                    collected_at=curr.collected_at.isoformat() + "Z",
                )
            )
    return result


@router.get("/history/all", response_model=list[dict])
def get_all_rankings_history(limit: int = 60, db: Session = Depends(get_db)):
    """모든 추적 상품×키워드 조합의 히스토리를 한번에 반환."""
    products = db.query(TrackedProduct).filter(TrackedProduct.is_active == True).all()  # noqa: E712
    if not products:
        return []
    product_ids = [p.id for p in products]

    # 상품×키워드 조합마다 개별 쿼리 대신 한 번에 조회 후 그룹당 limit건만 추림 (N+1 방지)
    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    rows = (
        db.query(ProductRankHistory)
        .filter(ProductRankHistory.product_id.in_(product_ids), ProductRankHistory.collected_at >= cutoff)
        .order_by(desc(ProductRankHistory.collected_at))
        .all()
    )
    history_by_key: dict[tuple[int, str], list[ProductRankHistory]] = {}
    for r in rows:
        bucket = history_by_key.setdefault((r.product_id, r.keyword), [])
        if len(bucket) < limit:
            bucket.append(r)

    result = []
    for product in products:
        for pk in product.keywords:
            bucket = history_by_key.get((product.id, pk.keyword))
            if bucket:
                result.append({
                    "product_id": product.id,
                    "product_name": product.product_name,
                    "store_name": product.store.name,
                    "keyword": pk.keyword,
                    "history": [{"rank": r.rank, "collected_at": r.collected_at.isoformat() + "Z"} for r in reversed(bucket)],
                })
    return result


@router.get("/products/{product_id}/history", response_model=list[dict])
def get_product_rank_history(product_id: int, keyword: str, limit: int = 30, db: Session = Depends(get_db)):
    rows = (
        db.query(ProductRankHistory)
        .filter(
            ProductRankHistory.product_id == product_id,
            ProductRankHistory.keyword == keyword,
        )
        .order_by(desc(ProductRankHistory.collected_at))
        .limit(limit)
        .all()
    )
    return [{"rank": r.rank, "collected_at": r.collected_at.isoformat() + "Z"} for r in reversed(rows)]


@router.get("/keywords", response_model=list[KeywordTop10Out])
def get_keyword_top10(db: Session = Depends(get_db)):
    keywords = db.query(WatchKeyword).filter(WatchKeyword.is_active == True).all()  # noqa: E712
    our_mall_map = {s.mall_name.replace(' ', '').lower(): s.name for s in db.query(Store).all()}
    result = []
    for wk in keywords:
        latest_ts = (
            db.query(KeywordTop10History.collected_at)
            .filter(KeywordTop10History.watch_keyword_id == wk.id)
            .order_by(desc(KeywordTop10History.collected_at))
            .first()
        )
        if not latest_ts:
            continue

        # 이전 수집 데이터 (순위·가격 변동 감지용)
        prev_ts = (
            db.query(KeywordTop10History.collected_at)
            .filter(
                KeywordTop10History.watch_keyword_id == wk.id,
                KeywordTop10History.collected_at < latest_ts[0],
            )
            .order_by(desc(KeywordTop10History.collected_at))
            .first()
        )
        prev_data: dict[str, dict] = {}
        if prev_ts:
            for r in (
                db.query(KeywordTop10History)
                .filter(
                    KeywordTop10History.watch_keyword_id == wk.id,
                    KeywordTop10History.collected_at == prev_ts[0],
                )
                .all()
            ):
                prev_data[r.naver_product_id] = {"rank": r.rank, "price": r.price}

        rows = (
            db.query(KeywordTop10History)
            .filter(
                KeywordTop10History.watch_keyword_id == wk.id,
                KeywordTop10History.collected_at == latest_ts[0],
            )
            .order_by(KeywordTop10History.rank)
            .all()
        )
        for row in rows:
            prev = prev_data.get(row.naver_product_id, {})
            result.append(
                KeywordTop10Out(
                    keyword=wk.keyword,
                    rank=row.rank,
                    product_name=row.product_name,
                    mall_name=row.mall_name,
                    product_url=row.product_url,
                    price=row.price,
                    collected_at=row.collected_at.isoformat() + "Z",
                    prev_rank=prev.get("rank"),
                    prev_price=prev.get("price"),
                    our_store_name=our_mall_map.get(row.mall_name.replace(' ', '').lower()),
                )
            )
    return result


@router.get("/products/{product_id}/tag-history")
def get_tag_history(product_id: int, db: Session = Depends(get_db)):
    """상품 검색태그 변경 이력 (최근 30건, 최초 기준값 제외)."""
    from backend.models import ProductTagHistory
    rows = (
        db.query(ProductTagHistory)
        .filter(
            ProductTagHistory.product_id == product_id,
            ProductTagHistory.old_tags != "",  # 최초 기준값 제외
        )
        .order_by(ProductTagHistory.changed_at.desc())
        .limit(30)
        .all()
    )
    return [
        {
            "old_tags": r.old_tags.split(",") if r.old_tags else [],
            "new_tags": r.new_tags.split(",") if r.new_tags else [],
            "changed_at": r.changed_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        for r in rows
    ]


@router.get("/debug/page-title/{product_id}")
def debug_page_title(product_id: int, db: Session = Depends(get_db)):
    """SmartStore 페이지 크롤링으로 상품명 필드 확인."""
    import json, re as _re, httpx
    product = db.query(TrackedProduct).filter(TrackedProduct.id == product_id).first()
    if not product:
        return {"error": "product not found"}
    url = product.product_url
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            resp = client.get(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "ko-KR,ko;q=0.9",
            })
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}", "url": url}
        m = _re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, _re.DOTALL)
        if not m:
            return {"error": "no __NEXT_DATA__", "url": url}
        nd = json.loads(m.group(1))
        detail = nd["props"]["pageProps"]["initialState"]["product"]["productDetail"]
        name_candidates = {
            "name": detail.get("name"),
            "channelProductDisplayName": detail.get("channelProductDisplayName"),
            "productName": detail.get("productName"),
        }
        return {
            "url": url,
            "status": resp.status_code,
            "stored_naver_title": product.naver_title,
            "stored_product_name": product.product_name,
            "name_candidates": name_candidates,
            "all_detail_keys": list(detail.keys()),
        }
    except Exception as e:
        return {"error": str(e), "url": url}


@router.get("/debug/page-tags/{product_id}")
def debug_page_tags(product_id: int, db: Session = Depends(get_db)):
    """SmartStore 페이지에서 태그 추출 테스트."""
    import json, re, httpx
    product = db.query(TrackedProduct).filter(TrackedProduct.id == product_id).first()
    if not product:
        return {"error": "product not found"}
    url = product.product_url
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            resp = client.get(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "ko-KR,ko;q=0.9",
            })
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.DOTALL)
        if not m:
            return {"error": "no NEXT_DATA", "status": resp.status_code, "url": url}
        nd = json.loads(m.group(1))
        detail = nd["props"]["pageProps"]["initialState"]["product"]["productDetail"]
        da = detail.get("detailAttribute", {})
        seo = da.get("seoInfo", {})
        seller_tags = seo.get("sellerTags", [])
        return {
            "url": url,
            "status": resp.status_code,
            "seller_tags": seller_tags,
            "seo_keys": list(seo.keys()) if seo else [],
            "da_keys": list(da.keys())[:20],
        }
    except Exception as e:
        return {"error": str(e), "url": url}


@router.get("/debug/tag-baseline/{product_id}")
def debug_tag_baseline(product_id: int, db: Session = Depends(get_db)):
    """기준값 포함 태그 이력 전체 조회."""
    from backend.models import ProductTagHistory
    rows = (
        db.query(ProductTagHistory)
        .filter(ProductTagHistory.product_id == product_id)
        .order_by(ProductTagHistory.changed_at.desc())
        .limit(10)
        .all()
    )
    return [{"old_tags": r.old_tags, "new_tags": r.new_tags, "changed_at": r.changed_at.isoformat()} for r in rows]


@router.get("/products/{product_id}/title-history")
def get_title_history(product_id: int, db: Session = Depends(get_db)):
    """상품 제목 변경 이력 (최근 30건)."""
    rows = (
        db.query(ProductTitleHistory)
        .filter(ProductTitleHistory.product_id == product_id)
        .order_by(desc(ProductTitleHistory.changed_at))
        .limit(30)
        .all()
    )
    return [
        {
            "old_title": r.old_title,
            "new_title": r.new_title,
            "changed_at": r.changed_at.isoformat() + "Z",
        }
        for r in rows
    ]


@router.get("/recent-changes")
def get_recent_changes(days: int = 7, db: Session = Depends(get_db)):
    """최근 N일 제목·태그 변경을 전 상품 통합해서 최신순으로 반환.

    상품 아코디언을 하나씩 열어야만 이력이 보여서, 55개 중 뭐가 언제 바뀌었는지
    한눈에 볼 방법이 없었다. 순위 추이 탭 상단 요약이 이 응답을 쓴다.
    """
    from backend.models import ProductTagHistory

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    products = {p.id: p for p in db.query(TrackedProduct).all()}

    def _meta(product_id: int) -> dict | None:
        p = products.get(product_id)
        if not p:
            return None
        return {
            "product_id": p.id,
            "product_name": p.product_name,
            "store_name": p.store.name if p.store else "",
        }

    changes: list[dict] = []

    for r in (
        db.query(ProductTitleHistory)
        .filter(ProductTitleHistory.changed_at >= cutoff)
        .order_by(desc(ProductTitleHistory.changed_at))
        .all()
    ):
        meta = _meta(r.product_id)
        if meta:
            changes.append({
                **meta,
                "type": "title",
                "changed_at": r.changed_at.isoformat() + "Z",
                "old_title": r.old_title,
                "new_title": r.new_title,
            })

    for r in (
        db.query(ProductTagHistory)
        .filter(ProductTagHistory.changed_at >= cutoff, ProductTagHistory.old_tags != "")
        .order_by(desc(ProductTagHistory.changed_at))
        .all()
    ):
        meta = _meta(r.product_id)
        if not meta:
            continue
        old = [t for t in r.old_tags.split(",") if t]
        new = [t for t in r.new_tags.split(",") if t]
        changes.append({
            **meta,
            "type": "tag",
            "changed_at": r.changed_at.isoformat() + "Z",
            "removed": [t for t in old if t not in new],
            "added": [t for t in new if t not in old],
        })

    changes.sort(key=lambda c: c["changed_at"], reverse=True)
    return {"days": days, "changes": changes}


@router.get("/debug/commerce-title/{product_id}")
def debug_commerce_title(product_id: int, db: Session = Depends(get_db)):
    """커머스 API의 채널 노출명 vs 원상품명 대조.

    검색에는 새 제목이 뜨는데 이력엔 안 남던 상품(pid=8 등)이 정말
    '채널 노출명만 바뀐' 경우인지 확인하는 용도.
    """
    from backend.commerce import fetch_product_commerce_result

    product = db.get(TrackedProduct, product_id)
    if not product:
        return {"error": "product not found"}
    result = fetch_product_commerce_result(
        product.naver_product_id,
        product.store.commerce_id_key if product.store else None,
        product.store.commerce_secret_key if product.store else None,
    )
    info = result["info"]
    return {
        "product_id": product_id,
        "store": product.store.name if product.store else None,
        "naver_product_id": product.naver_product_id,
        "commerce_ok": result["ok"],
        # 실패했을 때 왜 실패했는지 — 예전엔 commerce_ok=false 하나로 끝나서
        # 자격증명 만료인지 레이트리밋인지 구분할 수 없었다.
        "reason": result["reason"],
        "detail": (str(result["detail"])[:300] if result.get("detail") else None),
        "http_status": result.get("http_status"),
        "ip_blocked": result.get("ip_blocked", False),
        "channel_name": info["channel_name"] if info else None,
        "channel_name_path": info["channel_name_path"] if info else None,
        "origin_name": info["origin_name"] if info else None,
        "used_name": info["name"] if info else None,
        "stored_naver_title": product.naver_title,
        "app_display_name": product.product_name,
    }


@router.get("/debug/commerce-raw/{product_id}")
def debug_commerce_raw(product_id: int, db: Session = Depends(get_db)):
    """커머스 API 응답의 최상위 키와 '이름'류 필드만 확인.

    채널 노출명이 실제로 어느 경로에 오는지 몰라서 추측으로 필드를 고르면
    조용히 None을 받고 엉뚱한 값으로 폴백한다 — 한 번 눈으로 보고 정한다.
    """
    from backend.commerce import fetch_product_commerce_debug

    product = db.get(TrackedProduct, product_id)
    if not product:
        return {"error": "product not found"}
    return {
        "product_id": product_id,
        "store": product.store.name if product.store else None,
        **(fetch_product_commerce_debug(
            product.naver_product_id,
            product.store.commerce_id_key if product.store else None,
            product.store.commerce_secret_key if product.store else None,
        ) or {"error": "commerce api failed"}),
    }


@router.get("/rank-changes")
def get_rank_changes(threshold: int = 5, db: Session = Depends(get_db)):
    """24시간 내 최대 급변동 항목 반환.
    - 변동 발생 후 다음 수집에서 유지되어도 24시간은 배너에 고정
    - curr_rank는 항상 최신 순위로 갱신
    - 24시간 내 여러 번 변동 시 가장 큰 단일 변동 기준으로 표시
    """
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    # 여유분(1회 수집) 포함해 최대 5건 조회
    products = db.query(TrackedProduct).filter(TrackedProduct.is_active == True).all()  # noqa: E712
    result = []
    for product in products:
        for pk in product.keywords:
            rows = (
                db.query(ProductRankHistory)
                .filter(
                    ProductRankHistory.product_id == product.id,
                    ProductRankHistory.keyword == pk.keyword,
                )
                .order_by(desc(ProductRankHistory.collected_at))
                .limit(6)
                .all()
            )
            if not rows:
                continue

            curr_record = rows[0]
            curr_rank = curr_record.rank

            # 24시간 내 연속 쌍에서 최대 변동 탐색
            best_diff = 0
            best_prev_rank = None
            best_change_time = None

            for i in range(len(rows) - 1):
                r_new = rows[i]
                r_old = rows[i + 1]
                r_new_utc = r_new.collected_at.replace(tzinfo=timezone.utc) if r_new.collected_at.tzinfo is None else r_new.collected_at
                if r_new_utc < cutoff:
                    break  # 이후는 24h 바깥
                if r_new.rank is None or r_old.rank is None:
                    continue
                diff = r_old.rank - r_new.rank  # 양수=상승
                if abs(diff) > abs(best_diff):
                    best_diff = diff
                    best_prev_rank = r_old.rank
                    best_change_time = r_new_utc

            if abs(best_diff) >= threshold and best_prev_rank is not None:
                result.append({
                    "product_name": product.product_name,
                    "store_name": product.store.name if product.store else "",
                    "keyword": pk.keyword,
                    "curr_rank": curr_rank,
                    "prev_rank": best_prev_rank,
                    "diff": best_diff,
                    "type": "surge" if best_diff > 0 else "drop",
                    "collected_at": best_change_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
    result.sort(key=lambda x: -abs(x["diff"]))
    return result


@router.get("/debug/product-page")
def debug_product_page(product_url: str):
    """SmartStore 상품 페이지 __NEXT_DATA__ 키 구조 확인용."""
    import httpx, json, re as _re
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            resp = client.get(product_url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "ko-KR,ko;q=0.9",
            })
        m = _re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, _re.DOTALL)
        if not m:
            return {"error": "no __NEXT_DATA__", "status": resp.status_code}
        nd = json.loads(m.group(1))
        detail = nd["props"]["pageProps"]["initialState"]["product"]["productDetail"]
        # 태그 관련 키만 추출
        tag_keys = {k: v for k, v in detail.items() if "tag" in k.lower()}
        all_keys = list(detail.keys())
        return {"tag_fields": tag_keys, "all_keys": all_keys}
    except Exception as e:
        return {"error": str(e)}


@router.get("/debug/search")
def debug_search(keyword: str, db: Session = Depends(get_db)):
    """키워드 검색 결과 원본 확인 (에러 포함)."""
    result = search_keyword_with_error(keyword)
    products = db.query(TrackedProduct).filter(TrackedProduct.is_active == True).all()  # noqa: E712

    result_items = []
    for i, item in enumerate(result["items"][:50], start=1):
        matched_product = None
        for p in products:
            if _item_matches_product(item, p):
                matched_product = p.product_name
                break
        result_items.append({
            "rank": i,
            "productId": item.get("productId"),
            "title": re.sub(r"<[^>]+>", "", item.get("title", "")),
            "mallName": item.get("mallName"),
            "link": item.get("link", ""),
            "matched": matched_product,
        })

    tracked = [{"id": p.id, "name": p.product_name, "naver_product_id": p.naver_product_id} for p in products]
    return {
        "keyword": keyword,
        "api_status": result.get("status_code"),
        "api_ok": result.get("ok"),
        "api_error": result.get("error"),
        "api_raw_error": result.get("raw"),
        "total_results": len(result["items"]),
        "tracked_products": tracked,
        "items": result_items,
    }



@router.post("/collect/product/{product_id}")
def collect_single_product(product_id: int, db: Session = Depends(get_db)):
    """특정 상품의 키워드만 즉시 수집 (텔레그램 알림 없음)."""
    import re as _re
    from backend.collector import (
        _search_keyword,
        _fetch_page_metrics,
        collect_lock,
        record_title_and_tag_changes,
    )
    from backend.commerce import fetch_product_commerce_info
    from fastapi import HTTPException

    product = db.get(TrackedProduct, product_id)
    if not product or not product.is_active:
        raise HTTPException(status_code=404, detail="Product not found")

    # 전체 수집과 겹치면 둘 다 옛 naver_title을 읽어 같은 변경을 두 번 기록한다.
    if not collect_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="이미 수집이 진행 중입니다. 잠시 후 다시 시도해 주세요.")

    try:
        now = datetime.now(timezone.utc)
        found_title = None
        saved = 0

        for pk in product.keywords:
            items = _search_keyword(pk.keyword)
            if items is None:
                # 조회 실패/구조 변경 — '순위 없음'으로 오기록하지 않고 건너뛴다
                continue
            rank = None
            for item in items:
                if _item_matches_product(item, product):
                    # 배열 위치가 아니라 네이버가 준 실제 순위
                    rank = item["rank"]
                    if found_title is None:
                        found_title = _re.sub(r"<[^>]+>", "", item.get("title", "")).strip()
                    break
            db.add(ProductRankHistory(
                product_id=product.id,
                keyword=pk.keyword,
                rank=rank,
                collected_at=now,
                observation_status="OBSERVED" if rank is not None else "NOT_OBSERVED_WITHIN_LIMIT",
                max_observed_rank=SEARCH_DISPLAY,
            ))
            saved += 1

        # 제목·태그 변경 감지 — 전체 수집과 같은 함수에 위임한다.
        # 여기에 복붙해두면 한쪽만 고쳐지고 다른 쪽이 조용히 어긋난다.
        m = _fetch_page_metrics(product.product_url, product.naver_product_id)
        scraped_title = m.pop("scraped_title", None) if m else None
        scraped_tags = m.pop("scraped_tags", None) if m else None

        commerce_info = fetch_product_commerce_info(
            product.naver_product_id,
            product.store.commerce_id_key if product.store else None,
            product.store.commerce_secret_key if product.store else None,
        )

        record_title_and_tag_changes(
            db, product, now,
            scraped_title=scraped_title,
            scraped_tags=scraped_tags,
            commerce_info=commerce_info,
            found_title=found_title,
        )

        db.commit()
        return {"product_id": product_id, "product_name": product.product_name, "keywords_collected": saved}
    finally:
        collect_lock.release()


@router.post("/collect")
def manual_collect(db: Session = Depends(get_db)):
    """수동 수집 트리거."""
    import os
    prev_ranks: dict[tuple, int | None] = {}
    products = db.query(TrackedProduct).filter(TrackedProduct.is_active == True).all()  # noqa: E712
    for p in products:
        for pk in p.keywords:
            latest = (
                db.query(ProductRankHistory)
                .filter(ProductRankHistory.product_id == p.id, ProductRankHistory.keyword == pk.keyword)
                .order_by(desc(ProductRankHistory.collected_at))
                .first()
            )
            prev_ranks[(p.id, pk.keyword)] = latest.rank if latest else None

    result = collect_all(db)
    if result.get("skipped"):
        # 스케줄러 수집이 아직 돌고 있다. 겹쳐 돌리면 제목 변경 이력이 중복된다.
        return {"skipped": True, "message": "이미 수집이 진행 중입니다. 잠시 후 다시 시도해 주세요."}

    # 스토어별 데이터: alerts(5위이상 급변동), changes(2위이상 summary용)
    store_data: dict[int, dict] = {}
    for p in products:
        if p.store_id not in store_data:
            token_key = (p.store.telegram_token_key if p.store else None) or "TELEGRAM_BOT_TOKEN"
            store_data[p.store_id] = {
                "alerts": [],
                "changes": [],
                "chat_id": p.store.telegram_chat_id if p.store else None,
                "bot_token": os.environ.get(token_key),
            }
        for pk in p.keywords:
            latest = (
                db.query(ProductRankHistory)
                .filter(ProductRankHistory.product_id == p.id, ProductRankHistory.keyword == pk.keyword)
                .order_by(desc(ProductRankHistory.collected_at))
                .first()
            )
            curr_rank = latest.rank if latest else None
            prev_rank = prev_ranks.get((p.id, pk.keyword))
            if prev_rank is not None and curr_rank is not None:
                diff = prev_rank - curr_rank  # 양수=상승
                if abs(diff) >= 2:
                    store_data[p.store_id]["changes"].append(
                        {"product": p.product_name, "keyword": pk.keyword,
                         "prev": prev_rank, "curr": curr_rank, "diff": diff}
                    )
                if abs(diff) >= 5:
                    store_data[p.store_id]["alerts"].append(
                        {"product": p.product_name, "keyword": pk.keyword, "prev": prev_rank, "curr": curr_rank}
                    )
            elif prev_rank is None and curr_rank is not None:
                store_data[p.store_id]["alerts"].append(
                    {"product": p.product_name, "keyword": pk.keyword, "prev": None, "curr": curr_rank}
                )

    total_alerts = 0
    for info in store_data.values():
        if info["alerts"]:
            send_rank_alert(info["alerts"], chat_id=info["chat_id"], bot_token=info["bot_token"])
            total_alerts += len(info["alerts"])

    for info in store_data.values():
        if info["chat_id"] or info["bot_token"]:
            send_collection_summary(
                result,
                changes=info["changes"],
                chat_id=info["chat_id"],
                bot_token=info["bot_token"],
            )

    return {**result, "alerts_sent": total_alerts}
