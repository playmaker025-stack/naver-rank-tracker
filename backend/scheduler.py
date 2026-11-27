from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from backend.collector import collect_all
from backend.database import SessionLocal
from backend.telegram import send_rank_alert, send_collection_summary
from backend.models import KeywordCompetitorSnapshot, ProductRankHistory, TrackedProduct
from sqlalchemy import desc

scheduler = BackgroundScheduler(timezone="Asia/Seoul")


COMMERCE_ALERT_TYPE = "commerce_api_error"


def commerce_credential_sets(db) -> list[dict]:
    """활성 상품이 실제로 쓰는 커머스 자격증명 세트를 중복 없이 모은다.

    커머스 API 앱은 판매자 계정 단위라 스토어마다 자격증명이 다르다. 자격증명
    지정이 없는 스토어는 기본값(DEFAULT_ID_KEY)으로 떨어지므로 같은 세트로 묶인다.

    반환: [{"id_key", "secret_key", "stores": [스토어명...]}]
    """
    from backend.commerce import DEFAULT_ID_KEY, DEFAULT_SECRET_KEY

    grouped: dict[tuple, dict] = {}
    products = db.query(TrackedProduct).filter(TrackedProduct.is_active == True).all()  # noqa: E712
    for p in products:
        store = p.store
        id_key = (store.commerce_id_key if store else None) or DEFAULT_ID_KEY
        secret_key = (store.commerce_secret_key if store else None) or DEFAULT_SECRET_KEY
        key = (id_key, secret_key)
        entry = grouped.setdefault(key, {"id_key": id_key, "secret_key": secret_key, "stores": []})
        name = (store.name if store else None) or f"store#{p.store_id}"
        if name not in entry["stores"]:
            entry["stores"].append(name)
    return list(grouped.values())


def _sync_commerce_alert(db, cred_set: dict, result: dict) -> bool:
    """검사 결과를 SystemAlert에 반영한다. 새로 생긴 장애면 True를 돌려준다.

    중복 방지가 목적이다. 예전 구현은 실패할 때마다 매 수집(1일 2회)에 텔레그램을
    보내도록 돼 있어, 장애가 길어지면 같은 메시지를 계속 받게 된다. 여기서는
    '같은 자격증명에 대해 아직 해제되지 않은 알림'이 있으면 조용히 넘기고,
    상태가 바뀔 때만(새 장애 발생 / 복구) 알린다.

    SystemAlert.keyword 컬럼을 자격증명 env 변수명 보관용으로 쓴다 — 이 테이블은
    원래 키워드 단위 알림을 염두에 둔 것이지만 현재 대시보드에서 렌더링하지
    않으므로, 중복 판정 키로 재사용해도 표시가 깨질 데가 없다.
    """
    from backend.models import SystemAlert

    id_key = cred_set["id_key"]
    existing = (
        db.query(SystemAlert)
        .filter(
            SystemAlert.type == COMMERCE_ALERT_TYPE,
            SystemAlert.keyword == id_key,
            SystemAlert.is_dismissed == False,  # noqa: E712
        )
        .first()
    )

    if result["ok"]:
        # 복구됨 — 떠 있던 알림을 내린다.
        if existing:
            existing.is_dismissed = True
        return False

    stores = ", ".join(cred_set["stores"])
    detail = result.get("detail") or ""
    reason_text = f"[{id_key}] {stores} — {result.get('reason')}"
    if detail:
        reason_text = f"{reason_text}: {detail[:200]}"

    if existing:
        # 이미 알린 장애. 사유가 바뀌었으면 기록만 갱신하고 재알림은 하지 않는다.
        existing.reason = reason_text
        return False

    db.add(SystemAlert(type=COMMERCE_ALERT_TYPE, reason=reason_text, keyword=id_key))
    return True


def _check_commerce_ip_and_alert() -> None:
    """커머스 API 연동 실패(IP 차단, 프록시 오류, 자격증명 만료 등)를 스토어별로 검사.

    예전에는 인자 없는 check_commerce_ip()를 한 번만 불러 **기본 자격증명만**
    검사했다. 스토어별 _ID_2/_ID_3이 죽어도 알림이 가지 않았고, 그게 전담판다
    상품이 두 달 가까이 조회되지 않는데도 아무 통보가 없던 직접 원인이다.
    이제 활성 상품이 쓰는 모든 자격증명 세트를 각각 검사한다.
    """
    from backend.commerce import check_commerce_ip, get_current_ip
    from backend.telegram import _send
    import logging

    db = SessionLocal()
    try:
        cred_sets = commerce_credential_sets(db)
        if not cred_sets:
            return

        new_failures: list[tuple[dict, dict]] = []
        for cred_set in cred_sets:
            try:
                result = check_commerce_ip(cred_set["id_key"], cred_set["secret_key"])
            except Exception as exc:
                logging.exception("커머스 자격증명 검사 실패: %s", cred_set["id_key"])
                result = {"ok": False, "reason": "check_crashed",
                          "detail": f"{type(exc).__name__}: {exc}", "ip_blocked": False}
            if not result["ok"]:
                logging.warning(
                    "Commerce check failed. id_key=%s stores=%s reason=%s detail=%s",
                    cred_set["id_key"], cred_set["stores"],
                    result.get("reason"), result.get("detail"),
                )
            if _sync_commerce_alert(db, cred_set, result):
                new_failures.append((cred_set, result))
        db.commit()
    finally:
        db.close()

    if not new_failures:
        return

    ip = get_current_ip()
    lines = [f"⚠️ <b>[커머스 API] 연동 실패 {len(new_failures)}건</b>",
             f"현재 서버 IP: <code>{ip}</code>", ""]
    any_ip_blocked = False
    for cred_set, result in new_failures:
        stores = ", ".join(cred_set["stores"])
        lines.append(f"• <b>{stores}</b> (<code>{cred_set['id_key']}</code>)")
        lines.append(f"  사유: <code>{result.get('reason')}</code>")
        if result.get("detail"):
            lines.append(f"  상세: <code>{str(result['detail'])[:150]}</code>")
        if result.get("ip_blocked"):
            any_ip_blocked = True
    lines.append("")
    if any_ip_blocked:
        lines.append("네이버 스마트스토어 센터 → 외부 서비스 연동 → API 설정에서")
        lines.append("위 IP를 허용 IP로 등록해 주세요.")
    lines.append("해당 스토어의 제목·태그 변경 감지가 작동하지 않습니다.")
    lines.append("(같은 장애는 반복 알리지 않습니다. 대시보드 알림을 해제하면 다시 알립니다.)")
    _send("\n".join(lines))


def _run_collection():
    """수집 실행 래퍼. 예외가 나도 반드시 알림이 가도록 감싼다.

    2026-08-01~08-05에 네이버 쇼핑검색 API 종료로 collect_all이 매번 예외를 던졌는데,
    여기서 잡지 않아 아래 알림 코드까지 도달하지 못했고 5일간 아무도 모른 채
    데이터가 비어 있었다. 조용히 죽는 것만은 막는다."""
    import logging
    try:
        _run_collection_inner()
    except Exception as e:
        logging.exception("수집 실패")
        try:
            from backend.telegram import _send
            _send(
                f"🚨 <b>순위 수집 실패</b>\n"
                f"<code>{type(e).__name__}: {e}</code>\n\n"
                f"순위 데이터가 쌓이지 않고 있습니다. 서버 로그를 확인해 주세요."
            )
        except Exception:
            logging.exception("실패 알림 발송도 실패")


def _run_collection_inner():
    # 자격증명 검사는 진단이다 — 여기서 터져도 순위 수집은 계속돼야 한다.
    # 예전 구현은 호출 하나뿐이었지만 이제 DB 조회 + 스토어별 네트워크 호출을
    # 하므로 실패 지점이 늘었다. 진단이 본업을 막는 구조를 만들지 않는다.
    import logging as _logging
    try:
        _check_commerce_ip_and_alert()
    except Exception:
        _logging.exception("커머스 자격증명 검사 실패 — 순위 수집은 계속 진행한다")
    db = SessionLocal()
    try:
        products = db.query(TrackedProduct).filter(TrackedProduct.is_active == True).all()  # noqa: E712
        prev_ranks: Dict[Tuple, Optional[int]] = {}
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
            # 앞 회차가 아직 돌고 있다. 알림까지 진행하면 변동 없는 요약이 한 번 더 나간다.
            import logging as _logging
            _logging.warning("수집 건너뜀 — %s", result.get("reason"))
            return

        import os as _os
        # 스토어별 데이터: alerts(5위이상), changes(2위이상 summary용)
        store_data: Dict[int, dict] = {}
        for p in products:
            if p.store_id not in store_data:
                token_key = (p.store.telegram_token_key if p.store else None) or "TELEGRAM_BOT_TOKEN"
                store_data[p.store_id] = {
                    "alerts": [],
                    "changes": [],
                    "chat_id": p.store.telegram_chat_id if p.store else None,
                    "bot_token": _os.environ.get(token_key),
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

        for info in store_data.values():
            if info["alerts"]:
                send_rank_alert(info["alerts"], chat_id=info["chat_id"], bot_token=info["bot_token"])

        for info in store_data.values():
            if info["chat_id"] or info["bot_token"]:
                send_collection_summary(
                    result,
                    changes=info["changes"],
                    chat_id=info["chat_id"],
                    bot_token=info["bot_token"],
                )
    finally:
        db.close()


def _cleanup_old_snapshots(keep_days: int = 50):
    """50일 이상 된 경쟁사 스냅샷 자동 삭제."""
    db = SessionLocal()
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
        deleted = (
            db.query(KeywordCompetitorSnapshot)
            .filter(KeywordCompetitorSnapshot.collected_at < cutoff)
            .delete(synchronize_session=False)
        )
        db.commit()
        if deleted:
            import logging
            logging.info("경쟁사 스냅샷 자동 삭제: %d건 (50일 초과)", deleted)
    finally:
        db.close()


def start_scheduler():
    # CronTrigger에 timezone 명시 — Railway 서버는 UTC이므로 KST(UTC+9) 변환
    # 10:00 KST / 19:00 KST — 1일 2회 수집.
    # 쇼핑검색 API 종료 후 통합검색 파싱으로 전환하면서 3회에서 2회로 줄였다.
    # 키워드 244개 × 회당 1요청이라 3회면 하루 732요청이 되는데, 공식 API가 아니라
    # 봇으로 판정되면 유일하게 남은 수집 경로가 막힌다.
    kst = "Asia/Seoul"
    scheduler.add_job(_run_collection, CronTrigger(hour=10, minute=0, timezone=kst), id="collect_morning", replace_existing=True)
    scheduler.add_job(_run_collection, CronTrigger(hour=19, minute=0, timezone=kst), id="collect_evening", replace_existing=True)
    scheduler.add_job(_cleanup_old_snapshots, CronTrigger(day_of_week="sun", hour=3, minute=0, timezone=kst), id="cleanup_snapshots", replace_existing=True)
    scheduler.start()


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown()
