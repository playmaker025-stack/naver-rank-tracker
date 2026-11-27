"""스토어별 커머스 자격증명 검사 + 알림 중복 방지 테스트.

지키려는 것 두 가지:
1. 활성 상품이 쓰는 **모든** 자격증명 세트를 검사해야 한다. 예전 구현은 인자 없는
   check_commerce_ip()를 한 번 불러 기본 자격증명만 봤고, 스토어별 _ID_2/_ID_3이
   죽어도 알림이 가지 않았다 — 전담판다가 두 달간 조용히 죽어 있던 직접 원인.
2. 같은 장애를 반복 알리지 않아야 한다. 수집은 1일 2회 돌기 때문에 장애가
   길어지면 같은 메시지를 계속 받게 된다.
"""
from backend.models import Store, SystemAlert, TrackedProduct


def _make_store(db, name, id_key=None, secret_key=None):
    store = Store(
        name=name,
        mall_name=name,
        store_url=f"https://smartstore.naver.com/{name}",
        commerce_id_key=id_key,
        commerce_secret_key=secret_key,
    )
    db.add(store)
    db.flush()
    return store


def _make_product(db, store, naver_product_id="1", is_active=True):
    product = TrackedProduct(
        store_id=store.id,
        naver_product_id=naver_product_id,
        product_name=f"상품{naver_product_id}",
        product_url=f"https://smartstore.naver.com/main/products/{naver_product_id}",
        is_active=is_active,
    )
    db.add(product)
    db.flush()
    return product


# --------------------------------------------------- 자격증명 세트 수집

def test_collects_every_distinct_credential_set(db):
    """스토어별 자격증명이 각각 잡혀야 한다 — 이게 두 달 침묵의 핵심."""
    from backend.scheduler import commerce_credential_sets

    s1 = _make_store(db, "전담할인마", "NAVER_COMMERCE_CLIENT_ID_2", "NAVER_COMMERCE_CLIENT_SECRET_2")
    s2 = _make_store(db, "전담판다", "NAVER_COMMERCE_CLIENT_ID_3", "NAVER_COMMERCE_CLIENT_SECRET_3")
    _make_product(db, s1, "1")
    _make_product(db, s2, "2")

    sets = commerce_credential_sets(db)
    id_keys = sorted(s["id_key"] for s in sets)

    assert id_keys == ["NAVER_COMMERCE_CLIENT_ID_2", "NAVER_COMMERCE_CLIENT_ID_3"]


def test_stores_without_keys_fall_back_to_default(db):
    from backend.commerce import DEFAULT_ID_KEY
    from backend.scheduler import commerce_credential_sets

    store = _make_store(db, "만수르 베이퍼스", None, None)
    _make_product(db, store, "1")

    sets = commerce_credential_sets(db)
    assert len(sets) == 1
    assert sets[0]["id_key"] == DEFAULT_ID_KEY


def test_stores_sharing_a_credential_set_are_grouped(db):
    """같은 자격증명을 쓰는 스토어는 한 번만 검사한다 — 불필요한 호출은 레이트리밋을 부른다."""
    from backend.commerce import DEFAULT_ID_KEY
    from backend.scheduler import commerce_credential_sets

    a = _make_store(db, "스토어A", None, None)
    b = _make_store(db, "스토어B", None, None)
    _make_product(db, a, "1")
    _make_product(db, b, "2")

    sets = commerce_credential_sets(db)
    assert len(sets) == 1
    assert sets[0]["id_key"] == DEFAULT_ID_KEY
    assert sorted(sets[0]["stores"]) == ["스토어A", "스토어B"]


def test_inactive_products_are_ignored(db):
    from backend.scheduler import commerce_credential_sets

    store = _make_store(db, "중지된스토어", "NAVER_COMMERCE_CLIENT_ID_9", "S9")
    _make_product(db, store, "1", is_active=False)

    assert commerce_credential_sets(db) == []


# --------------------------------------------------- 알림 중복 방지

FAIL = {"ok": False, "reason": "token_failed", "detail": "invalid client", "ip_blocked": False}
OK = {"ok": True, "reason": None, "detail": None, "ip_blocked": False}
CRED = {"id_key": "NAVER_COMMERCE_CLIENT_ID_2", "secret_key": "S2", "stores": ["전담할인마"]}


def _undismissed(db):
    return (
        db.query(SystemAlert)
        .filter(SystemAlert.is_dismissed == False)  # noqa: E712
        .all()
    )


def test_first_failure_creates_alert_and_requests_notification(db):
    from backend.scheduler import COMMERCE_ALERT_TYPE, _sync_commerce_alert

    assert _sync_commerce_alert(db, CRED, FAIL) is True
    db.commit()

    alerts = _undismissed(db)
    assert len(alerts) == 1
    assert alerts[0].type == COMMERCE_ALERT_TYPE
    assert alerts[0].keyword == CRED["id_key"]
    assert "전담할인마" in alerts[0].reason
    assert "invalid client" in alerts[0].reason


def test_repeated_failure_does_not_renotify(db):
    """1일 2회 수집이므로, 재알림을 막지 않으면 같은 메시지를 계속 받는다."""
    from backend.scheduler import _sync_commerce_alert

    assert _sync_commerce_alert(db, CRED, FAIL) is True
    db.commit()
    assert _sync_commerce_alert(db, CRED, FAIL) is False
    assert _sync_commerce_alert(db, CRED, FAIL) is False
    db.commit()

    assert len(_undismissed(db)) == 1


def test_changed_reason_updates_record_without_renotifying(db):
    from backend.scheduler import _sync_commerce_alert

    _sync_commerce_alert(db, CRED, FAIL)
    db.commit()

    changed = dict(FAIL, reason="rate_limited", detail="too many requests")
    assert _sync_commerce_alert(db, CRED, changed) is False
    db.commit()

    alerts = _undismissed(db)
    assert len(alerts) == 1
    assert "rate_limited" in alerts[0].reason


def test_recovery_dismisses_the_alert(db):
    from backend.scheduler import _sync_commerce_alert

    _sync_commerce_alert(db, CRED, FAIL)
    db.commit()
    assert len(_undismissed(db)) == 1

    assert _sync_commerce_alert(db, CRED, OK) is False
    db.commit()
    assert _undismissed(db) == []


def test_renotifies_after_recovery(db):
    """복구 후 다시 죽으면 새 장애이므로 알려야 한다."""
    from backend.scheduler import _sync_commerce_alert

    _sync_commerce_alert(db, CRED, FAIL)
    db.commit()
    _sync_commerce_alert(db, CRED, OK)
    db.commit()

    assert _sync_commerce_alert(db, CRED, FAIL) is True


def test_separate_credential_sets_alert_independently(db):
    """한 스토어 장애가 다른 스토어 알림을 가려서는 안 된다."""
    from backend.scheduler import _sync_commerce_alert

    other = {"id_key": "NAVER_COMMERCE_CLIENT_ID_3", "secret_key": "S3", "stores": ["전담판다"]}

    assert _sync_commerce_alert(db, CRED, FAIL) is True
    assert _sync_commerce_alert(db, other, FAIL) is True
    db.commit()

    assert len(_undismissed(db)) == 2


def test_healthy_credentials_create_no_alert(db):
    from backend.scheduler import _sync_commerce_alert

    assert _sync_commerce_alert(db, CRED, OK) is False
    db.commit()
    assert _undismissed(db) == []
