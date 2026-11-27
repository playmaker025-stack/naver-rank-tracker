"""커머스 API 실패 사유 분류 테스트.

이 테스트가 지키려는 것: 커머스 API 조회가 실패했을 때 **왜** 실패했는지가
호출부에 전달되어야 한다. 예전에는 env 누락·토큰 거부·401·403·429·타임아웃이
모두 None 하나로 뭉개져서, 운영 중 스토어가 두 달간 죽어 있는데도 원인을
'자격증명 사망'으로 추정할 수밖에 없었다.

네트워크를 타지 않는다 — httpx 경계를 전부 대역으로 바꾼다.
"""
import pytest

from conftest import FakeResponse


# --------------------------------------------------------------- 상태코드 → 사유

@pytest.mark.parametrize(
    "status,expected",
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (429, "rate_limited"),
        (500, "http_error"),
        (502, "http_error"),
    ],
)
def test_reason_for_status(status, expected):
    from backend.commerce import _reason_for_status

    assert _reason_for_status(status) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("허용되지 않은 IP입니다", True),
        ("Not allowed IP address", True),
        ("invalid client", False),
        ("", False),
        (None, False),
    ],
)
def test_looks_ip_blocked(text, expected):
    from backend.commerce import _looks_ip_blocked

    assert _looks_ip_blocked(text) is expected


# --------------------------------------------------------------- 토큰 발급 경로

def test_env_missing_when_credentials_absent():
    from backend.commerce import REASON_ENV_MISSING, _request_access_token

    result = _request_access_token(None, None)
    assert result["token"] is None
    assert result["reason"] == REASON_ENV_MISSING


def test_env_missing_when_credentials_blank():
    from backend.commerce import REASON_ENV_MISSING, _request_access_token

    assert _request_access_token("", "")["reason"] == REASON_ENV_MISSING


def test_token_failed_carries_naver_message(fake_token_client, valid_secret):
    """네이버가 토큰을 거부하면 그 문구가 detail로 올라와야 한다."""
    from backend.commerce import REASON_TOKEN_FAILED, _request_access_token

    fake_token_client(FakeResponse(200, {"message": "invalid client secret"}))
    result = _request_access_token("cid", valid_secret)

    assert result["token"] is None
    assert result["reason"] == REASON_TOKEN_FAILED
    assert result["detail"] == "invalid client secret"
    assert result["ip_blocked"] is False


def test_token_failed_flags_ip_block(fake_token_client, valid_secret):
    from backend.commerce import _request_access_token

    fake_token_client(FakeResponse(200, {"message": "허용되지 않은 IP입니다"}))
    result = _request_access_token("cid", valid_secret)

    assert result["ip_blocked"] is True


def test_transport_error_is_distinct_from_credential_error(fake_token_client, valid_secret):
    """프록시·타임아웃 실패를 자격증명 문제와 섞으면 '키를 재발급해야 하나'로 헛다리를 짚는다."""
    from backend.commerce import REASON_TRANSPORT, _request_access_token

    fake_token_client(raises=OSError("proxy connect failed"))
    result = _request_access_token("cid", valid_secret)

    assert result["reason"] == REASON_TRANSPORT
    assert "proxy connect failed" in result["detail"]


def test_bad_payload_when_token_response_is_not_json(fake_token_client, valid_secret):
    from backend.commerce import REASON_BAD_PAYLOAD, _request_access_token

    fake_token_client(FakeResponse(200, None, text="<html>gateway</html>"))
    result = _request_access_token("cid", valid_secret)

    assert result["reason"] == REASON_BAD_PAYLOAD
    assert "gateway" in result["detail"]


def test_successful_token_is_cached(fake_token_client, valid_secret):
    from backend.commerce import _get_access_token_result, _token_cache

    client = fake_token_client(FakeResponse(200, {"access_token": "T1", "expires_in": 3600}))

    first = _get_access_token_result("cid", valid_secret)
    second = _get_access_token_result("cid", valid_secret)

    assert first["token"] == "T1"
    assert second["token"] == "T1"
    assert "cid" in _token_cache
    # 두 번째는 캐시에서 나와야 한다 — HTTP 호출은 한 번만
    assert len(client.calls) == 1


# --------------------------------------------------------------- 상품 조회 경로

@pytest.fixture()
def product_fetch(monkeypatch, valid_secret):
    """토큰은 성공했다고 두고, 상품 조회 응답만 바꿔 끼운다."""

    def _install(response=None, raises=None):
        from backend import commerce

        monkeypatch.setenv("NAVER_COMMERCE_CLIENT_ID", "cid")
        monkeypatch.setenv("NAVER_COMMERCE_CLIENT_SECRET", valid_secret)
        monkeypatch.setattr(
            commerce,
            "_get_access_token_result",
            lambda cid, sec: {"token": "T", "reason": None, "detail": None,
                              "http_status": None, "ip_blocked": False},
        )

        def _get(no, token):
            if raises:
                raise raises
            return response

        monkeypatch.setattr(commerce, "_get", _get)

    return _install


def test_forbidden_is_reported_as_forbidden(product_fetch):
    """403은 보통 '다른 스토어의 자격증명으로 조회'다 — 만료와 구분돼야 한다."""
    from backend.commerce import REASON_FORBIDDEN, fetch_product_commerce_result

    product_fetch(FakeResponse(403, None, text="forbidden"))
    result = fetch_product_commerce_result("123")

    assert result["ok"] is False
    assert result["reason"] == REASON_FORBIDDEN
    assert result["http_status"] == 403
    assert result["info"] is None


def test_rate_limited_is_reported_as_rate_limited(product_fetch):
    """레이트리밋을 자격증명 만료로 오진하면 멀쩡한 키를 재발급하게 된다."""
    from backend.commerce import REASON_RATE_LIMITED, fetch_product_commerce_result

    product_fetch(FakeResponse(429, None, text="too many requests"))
    result = fetch_product_commerce_result("123")

    assert result["reason"] == REASON_RATE_LIMITED
    assert result["http_status"] == 429


def test_transport_failure_during_product_fetch(product_fetch):
    from backend.commerce import REASON_TRANSPORT, fetch_product_commerce_result

    product_fetch(raises=TimeoutError("read timeout"))
    result = fetch_product_commerce_result("123")

    assert result["reason"] == REASON_TRANSPORT
    assert "read timeout" in result["detail"]


def test_successful_fetch_returns_names_and_tags(product_fetch):
    from backend.commerce import fetch_product_commerce_result

    product_fetch(FakeResponse(200, {
        "originProduct": {
            "name": "원상품명",
            "detailAttribute": {"seoInfo": {"sellerTags": [
                {"text": "태그A"}, {"text": " 태그B "}, {"text": ""},
            ]}},
        },
    }))
    result = fetch_product_commerce_result("123")

    assert result["ok"] is True
    assert result["reason"] is None
    assert result["info"]["origin_name"] == "원상품명"
    assert result["info"]["tags"] == ["태그A", "태그B"]


def test_info_wrapper_stays_backward_compatible(product_fetch):
    """기존 호출부(수집기·대시보드)는 dict|None 계약에 의존한다 — 깨뜨리면 안 된다."""
    from backend.commerce import fetch_product_commerce_info

    product_fetch(FakeResponse(403, None, text="forbidden"))
    assert fetch_product_commerce_info("123") is None

    product_fetch(FakeResponse(200, {"originProduct": {"name": "이름"}}))
    info = fetch_product_commerce_info("123")
    assert info is not None
    assert info["origin_name"] == "이름"
    # 래퍼는 진단 필드를 노출하지 않는다
    assert "ok" not in info
