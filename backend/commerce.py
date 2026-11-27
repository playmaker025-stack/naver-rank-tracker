"""네이버 커머스 API 클라이언트 — 판매자 상품 태그 조회."""
import base64
import os
import time

import bcrypt
import httpx

_COMMERCE_BASE = "https://api.commerce.naver.com/external"

# 기본 자격증명 env 변수명 (스토어 지정이 없을 때 사용)
DEFAULT_ID_KEY = "NAVER_COMMERCE_CLIENT_ID"
DEFAULT_SECRET_KEY = "NAVER_COMMERCE_CLIENT_SECRET"

# 토큰 캐시 (1시간 유효). 스토어마다 자격증명이 다르므로 client_id별로 따로 캐싱한다.
# 예전엔 캐시가 하나뿐이라 여러 스토어를 섞어 쓰면 남의 토큰을 재사용하게 된다.
_token_cache: dict[str, dict] = {}

# 실패 사유 분류.
# 예전엔 모든 실패가 None 하나로 뭉개져서, env 누락인지 자격증명 만료인지
# IP 차단인지 레이트리밋인지 구분할 방법이 아예 없었다. 그래서 운영 중
# 전담판다 상품이 두 달 가까이 조회되지 않는데도 원인을 '자격증명 사망'으로
# 추정할 수밖에 없었다. 사유를 남겨서 추정을 끝낸다.
REASON_ENV_MISSING = "env_missing"        # env 변수 자체가 비어 있음
REASON_TOKEN_FAILED = "token_failed"      # 토큰 발급 거부 (자격증명 오류·IP 차단 등)
REASON_UNAUTHORIZED = "unauthorized"      # 401 — 재발급 후에도 거부
REASON_FORBIDDEN = "forbidden"            # 403 — 보통 다른 스토어의 자격증명으로 조회
REASON_RATE_LIMITED = "rate_limited"      # 429
REASON_HTTP_ERROR = "http_error"          # 그 외 비200
REASON_TRANSPORT = "transport_error"      # 네트워크·프록시·타임아웃
REASON_BAD_PAYLOAD = "bad_payload"        # 200인데 JSON 파싱 실패

# 네이버가 IP 미등록을 알릴 때 쓰는 문구. check_commerce_ip의 기존 판정을 공유한다.
_IP_BLOCK_HINTS = ("허용되지 않은 IP", "허용되지 않은 아이피", "not allowed ip")


def _reason_for_status(status: int) -> str:
    if status == 401:
        return REASON_UNAUTHORIZED
    if status == 403:
        return REASON_FORBIDDEN
    if status == 429:
        return REASON_RATE_LIMITED
    return REASON_HTTP_ERROR


def _looks_ip_blocked(text: str | None) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(h.lower() in lowered for h in _IP_BLOCK_HINTS)


def resolve_credentials(id_key: str | None, secret_key: str | None) -> tuple[str | None, str | None]:
    """스토어에 지정된 env 변수명으로 자격증명을 읽는다. 지정이 없으면 기본값."""
    client_id = os.environ.get(id_key or DEFAULT_ID_KEY)
    client_secret = os.environ.get(secret_key or DEFAULT_SECRET_KEY)
    return client_id, client_secret


def _commerce_client() -> httpx.Client:
    """FIXIE_URL 환경변수가 있으면 고정 IP 프록시를 통해 요청."""
    proxy = os.environ.get("FIXIE_URL")
    return httpx.Client(proxy=proxy, timeout=10) if proxy else httpx.Client(timeout=10)


def _request_access_token(client_id: str | None, client_secret: str | None) -> dict:
    """토큰을 새로 발급한다 — 캐시를 보지도, 쓰지도 않는다.

    반환: {"token", "reason", "detail", "http_status", "ip_blocked"}
    성공이면 reason은 None. check_commerce_ip도 이 함수를 쓴다(예전엔 같은
    bcrypt 서명 로직이 두 곳에 복사돼 있었다).
    """
    if not client_id or not client_secret:
        return {"token": None, "reason": REASON_ENV_MISSING, "detail": None,
                "http_status": None, "ip_blocked": False}

    timestamp = str(int(time.time() * 1000))
    password = f"{client_id}_{timestamp}".encode("utf-8")
    hashed = bcrypt.hashpw(password, client_secret.encode("utf-8"))
    client_secret_sign = base64.b64encode(hashed).decode("utf-8")

    try:
        with _commerce_client() as client:
            resp = client.post(
                f"{_COMMERCE_BASE}/v1/oauth2/token",
                params={
                    "client_id": client_id,
                    "timestamp": timestamp,
                    "client_secret_sign": client_secret_sign,
                    "grant_type": "client_credentials",
                    "type": "SELF",
                },
                headers={"content-type": "application/x-www-form-urlencoded"},
            )
    except Exception as exc:
        # 프록시(FIXIE_URL) 장애·타임아웃이 여기로 온다. 자격증명 문제와 구분해야
        # "키를 재발급해야 하나"로 헛다리를 짚지 않는다.
        return {"token": None, "reason": REASON_TRANSPORT,
                "detail": f"{type(exc).__name__}: {exc}",
                "http_status": None, "ip_blocked": False}

    try:
        data = resp.json()
    except Exception:
        return {"token": None, "reason": REASON_BAD_PAYLOAD,
                "detail": (resp.text or "")[:200],
                "http_status": resp.status_code, "ip_blocked": False}

    token = data.get("access_token")
    if token:
        return {"token": token, "reason": None, "detail": None,
                "http_status": resp.status_code, "ip_blocked": False,
                "expires_in": data.get("expires_in", 3600)}

    detail = data.get("message") or data.get("error") or str(data)
    return {"token": None, "reason": REASON_TOKEN_FAILED, "detail": detail,
            "http_status": resp.status_code, "ip_blocked": _looks_ip_blocked(detail)}


def _get_access_token_result(client_id: str | None, client_secret: str | None) -> dict:
    """캐시를 거친 토큰 획득. 반환 형태는 _request_access_token과 같다."""
    if not client_id or not client_secret:
        return {"token": None, "reason": REASON_ENV_MISSING, "detail": None,
                "http_status": None, "ip_blocked": False}

    cached = _token_cache.get(client_id)
    if cached and cached["token"] and time.time() < cached["expires_at"] - 60:
        return {"token": cached["token"], "reason": None, "detail": None,
                "http_status": None, "ip_blocked": False}

    result = _request_access_token(client_id, client_secret)
    if result["token"]:
        _token_cache[client_id] = {
            "token": result["token"],
            "expires_at": time.time() + result.get("expires_in", 3600),
        }
    return result


def _get_access_token(client_id: str | None = None, client_secret: str | None = None) -> str | None:
    """기존 호출부 호환용 래퍼 — 사유가 필요하면 _get_access_token_result를 쓴다."""
    if client_id is None or client_secret is None:
        client_id, client_secret = resolve_credentials(None, None)
    return _get_access_token_result(client_id, client_secret)["token"]


def _get(channel_product_no: str, token: str) -> httpx.Response:
    with _commerce_client() as client:
        return client.get(
            f"{_COMMERCE_BASE}/v2/products/channel-products/{channel_product_no}",
            headers={"Authorization": f"Bearer {token}"},
        )


def _pick_channel_name(data: dict) -> tuple[str | None, str | None]:
    """채널 노출명과 그 출처 경로를 찾는다.

    채널 상품 블록 이름이 응답마다 달라서(channelProduct /
    smartstoreChannelProduct) 후보를 순서대로 본다. 2026-08-25에
    `channelProduct.channelProductDisplayName` 하나만 보다가 전부 None을 받고
    원상품명으로 조용히 폴백하고 있던 걸 발견해서 후보를 넓혔다.
    """
    candidates = [
        ("smartstoreChannelProduct", "channelProductName"),
        ("smartstoreChannelProduct", "channelProductDisplayName"),
        ("channelProduct", "channelProductDisplayName"),
        ("channelProduct", "channelProductName"),
    ]
    for block, key in candidates:
        val = (data.get(block) or {}).get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), f"{block}.{key}"
    return None, None


def fetch_product_commerce_debug(
    channel_product_no: str,
    id_key: str | None = None,
    secret_key: str | None = None,
) -> dict | None:
    """응답 구조 확인용 — 최상위 키와 '이름'류 필드만 추려서 반환.

    전체 payload를 그대로 노출하면 주문·판매자 정보까지 딸려 나오므로
    키 이름에 name이 들어간 문자열 필드만 경로와 함께 뽑는다.
    """
    client_id, client_secret = resolve_credentials(id_key, secret_key)
    token_result = _get_access_token_result(client_id, client_secret)
    token = token_result["token"]
    if not token:
        # 예전엔 None만 돌려줘서 라우터가 "commerce api failed"로 뭉갰다.
        return {"reason": token_result["reason"], "detail": token_result["detail"],
                "http_status": token_result["http_status"]}
    try:
        resp = _get(channel_product_no, token)
        if resp.status_code != 200:
            return {"http_status": resp.status_code}
        data = resp.json()
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}

    found: dict[str, str] = {}

    def walk(node, path="", depth=0):
        if depth > 3 or len(found) >= 40:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                p = f"{path}.{k}" if path else k
                if isinstance(v, str) and "name" in k.lower() and v.strip():
                    found[p] = v
                elif isinstance(v, (dict, list)):
                    walk(v, p, depth + 1)
        elif isinstance(node, list):
            for i, v in enumerate(node[:3]):
                walk(v, f"{path}[{i}]", depth + 1)

    walk(data)
    channel_name, channel_path = _pick_channel_name(data)
    return {
        "top_level_keys": list(data.keys()),
        "name_fields": found,
        "picked_channel_name": channel_name,
        "picked_from": channel_path,
    }


def fetch_product_commerce_result(
    channel_product_no: str,
    id_key: str | None = None,
    secret_key: str | None = None,
) -> dict:
    """fetch_product_commerce_info와 같은 조회를 하되 실패 사유를 함께 돌려준다.

    반환: {"ok", "info", "reason", "detail", "http_status", "ip_blocked"}
    성공이면 ok=True, info에 상품 정보, reason은 None.
    """
    client_id, client_secret = resolve_credentials(id_key, secret_key)
    token_result = _get_access_token_result(client_id, client_secret)
    token = token_result["token"]
    if not token:
        return {"ok": False, "info": None, "reason": token_result["reason"],
                "detail": token_result["detail"],
                "http_status": token_result["http_status"],
                "ip_blocked": token_result.get("ip_blocked", False)}

    def _fail(reason: str, detail: str | None = None, status: int | None = None) -> dict:
        return {"ok": False, "info": None, "reason": reason, "detail": detail,
                "http_status": status, "ip_blocked": _looks_ip_blocked(detail)}

    try:
        resp = _get(channel_product_no, token)
        if resp.status_code == 401:
            # 캐시된 토큰이 서버에서 무효화된 경우 — 한 번만 재발급해서 재시도한다.
            _token_cache.pop(client_id, None)
            retry = _get_access_token_result(client_id, client_secret)
            if not retry["token"]:
                return _fail(retry["reason"] or REASON_UNAUTHORIZED,
                             retry["detail"], retry["http_status"])
            resp = _get(channel_product_no, retry["token"])
        if resp.status_code != 200:
            return _fail(_reason_for_status(resp.status_code),
                         (resp.text or "")[:200], resp.status_code)
        data = resp.json()
        # 네이버 쇼핑 검색·스토어 페이지에 실제로 노출되는 건 채널 노출명이다.
        # 원상품명(originProduct.name)을 우선하면 채널 노출명만 바뀐 수정을
        # 영영 못 잡는다 — 검색 결과에는 새 제목이 뜨는데 이력엔 안 남는다.
        origin_name = (data.get("originProduct") or {}).get("name")
        channel_name, channel_path = _pick_channel_name(data)
        name = channel_name or origin_name
        seller_tags = (
            data.get("originProduct", {})
            .get("detailAttribute", {})
            .get("seoInfo", {})
            .get("sellerTags", [])
        )
        tags = [t.get("text", "").strip() for t in seller_tags if t.get("text")]
        return {
            "ok": True,
            "info": {
                "name": name,
                "channel_name": channel_name,
                "channel_name_path": channel_path,
                "origin_name": origin_name,
                "tags": tags,
            },
            "reason": None, "detail": None,
            "http_status": resp.status_code, "ip_blocked": False,
        }
    except Exception as exc:
        return _fail(REASON_TRANSPORT, f"{type(exc).__name__}: {exc}")


def fetch_product_commerce_info(
    channel_product_no: str,
    id_key: str | None = None,
    secret_key: str | None = None,
) -> dict | None:
    """커머스 API로 상품명·검색태그를 한 번에 가져온다.
    반환: {"name", "channel_name", "origin_name", "tags"} 또는 None(API 실패 시)

    id_key/secret_key는 해당 상품이 속한 스토어의 자격증명 env 변수명이다.
    커머스 API 앱은 판매자 계정 단위라, 다른 스토어 상품을 조회하면 403이 난다.

    실패 사유가 필요하면 fetch_product_commerce_result를 쓴다 — 이 함수는
    기존 호출부(수집기·대시보드)를 그대로 두기 위한 호환 래퍼다.
    """
    return fetch_product_commerce_result(channel_product_no, id_key, secret_key)["info"]


def fetch_product_tags(channel_product_no: str) -> list[str] | None:
    """커머스 API로 상품의 검색태그 목록을 가져온다."""
    info = fetch_product_commerce_info(channel_product_no)
    return info["tags"] if info else None


def fetch_product_name(channel_product_no: str) -> str | None:
    """커머스 API로 상품명을 가져온다."""
    info = fetch_product_commerce_info(channel_product_no)
    return info["name"] if info else None


def get_current_ip() -> str:
    """현재 서버가 외부로 나갈 때의 IP (프록시를 쓰면 프록시 IP가 아닌 점 주의)."""
    import httpx as _httpx
    try:
        r = _httpx.get("https://api.ipify.org?format=json", timeout=5)
        return r.json().get("ip", "unknown")
    except Exception:
        return "unknown"


def check_commerce_ip(id_key: str | None = None, secret_key: str | None = None) -> dict:
    """자격증명 한 세트의 연동 가능 여부 + 현재 서버 IP 반환.

    id_key/secret_key를 주면 해당 스토어 자격증명을 검사하고, 없으면 기본값을 본다.
    예전엔 인자가 없어 기본 자격증명만 검사했다 — 스토어별 _ID_2/_ID_3이 죽어도
    알림이 가지 않았고, 그게 전담판다가 두 달간 조용히 죽어 있던 이유다.

    반환: {"ok", "ip", "reason", "detail", "ip_blocked", "id_key"}
    """
    current_ip = get_current_ip()
    resolved_id_key = id_key or DEFAULT_ID_KEY
    client_id, client_secret = resolve_credentials(id_key, secret_key)

    # 캐시를 거치지 않고 새로 발급해, 실제로 지금 발급이 되는지 본다.
    result = _request_access_token(client_id, client_secret)
    if result["token"]:
        return {"ok": True, "ip": current_ip, "reason": None, "detail": None,
                "ip_blocked": False, "id_key": resolved_id_key}
    return {
        "ok": False,
        "ip": current_ip,
        "reason": result["reason"],
        "detail": result["detail"],
        "ip_blocked": result.get("ip_blocked", False),
        "id_key": resolved_id_key,
    }
