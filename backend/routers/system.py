from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import SystemAlert

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/commerce-status")
def commerce_status(db: Session = Depends(get_db)):
    """스토어별 커머스 API 연동 상태를 실패 사유와 함께 반환.

    예전엔 조회 실패가 전부 None으로 뭉개져서, 자격증명이 만료된 것인지 IP가
    막힌 것인지 레이트리밋인지 구분할 방법이 없었다. 그 탓에 두 달간 죽어 있던
    스토어의 원인을 '자격증명 사망'으로 추정만 할 수 있었다.

    주의: 이 엔드포인트는 자격증명 env 변수명과 네이버가 준 오류 문구를 노출한다
    (값은 노출하지 않는다). 디버그 엔드포인트 인증은 별도 과제로 남아 있다.
    """
    from backend.commerce import check_commerce_ip, get_current_ip
    from backend.scheduler import commerce_credential_sets

    cred_sets = commerce_credential_sets(db)
    results = []
    for cred_set in cred_sets:
        try:
            r = check_commerce_ip(cred_set["id_key"], cred_set["secret_key"])
        except Exception as exc:
            r = {"ok": False, "reason": "check_crashed",
                 "detail": f"{type(exc).__name__}: {exc}", "ip_blocked": False}
        results.append({
            "stores": cred_set["stores"],
            "id_key": cred_set["id_key"],
            "ok": r["ok"],
            "reason": r.get("reason"),
            "detail": (str(r["detail"])[:300] if r.get("detail") else None),
            "ip_blocked": r.get("ip_blocked", False),
        })
    return {
        "server_ip": get_current_ip(),
        "credential_sets": len(results),
        "failing": sum(1 for r in results if not r["ok"]),
        "results": results,
    }


@router.get("/alerts")
def get_alerts(db: Session = Depends(get_db)):
    alerts = (
        db.query(SystemAlert)
        .filter(SystemAlert.is_dismissed == False)  # noqa: E712
        .order_by(SystemAlert.created_at.desc())
        .limit(20)
        .all()
    )
    return [
        {
            "id": a.id,
            "type": a.type,
            "reason": a.reason,
            "keyword": a.keyword,
            "created_at": a.created_at.isoformat(),
        }
        for a in alerts
    ]


@router.post("/alerts/{alert_id}/dismiss")
def dismiss_alert(alert_id: int, db: Session = Depends(get_db)):
    db.query(SystemAlert).filter(SystemAlert.id == alert_id).update({"is_dismissed": True})
    db.commit()
    return {"ok": True}


@router.post("/alerts/dismiss-all")
def dismiss_all_alerts(db: Session = Depends(get_db)):
    db.query(SystemAlert).filter(SystemAlert.is_dismissed == False).update({"is_dismissed": True})  # noqa: E712
    db.commit()
    return {"ok": True}
