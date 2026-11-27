"""테스트 공용 설정.

backend.database는 **import 시점에** DATABASE_URL을 읽는다. 따라서 어떤 backend
모듈보다 먼저 테스트용 DB를 가리켜야 한다 — 이 파일 최상단에서 환경변수를 세팅하고,
backend import는 픽스처 안으로 미룬다.

sqlite의 :memory: 는 커넥션마다 별개의 DB가 되어 테이블이 사라지므로 임시 파일을 쓴다.
"""
import os
import shutil
import tempfile
from pathlib import Path

_TMPDIR = tempfile.mkdtemp(prefix="ranktracker-test-")
# SQLAlchemy URL은 슬래시를 쓴다 (Windows 백슬래시 금지)
os.environ["DATABASE_URL"] = "sqlite:///" + (Path(_TMPDIR) / "test.db").as_posix()

# 테스트가 실제 네트워크나 고정 IP 프록시를 타지 않도록 확실히 끊는다.
os.environ.pop("FIXIE_URL", None)

import pytest  # noqa: E402


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMPDIR, ignore_errors=True)


@pytest.fixture()
def db():
    """빈 테이블로 시작하는 DB 세션. 테스트마다 스키마를 새로 만든다."""
    from backend import models  # noqa: F401  모델을 메타데이터에 등록
    from backend.database import Base, SessionLocal, engine

    Base.metadata.create_all(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture(autouse=True)
def clear_token_cache():
    """토큰 캐시는 모듈 전역이라 테스트 간에 새면 결과가 뒤섞인다."""
    from backend.commerce import _token_cache

    _token_cache.clear()
    yield
    _token_cache.clear()


@pytest.fixture()
def valid_secret():
    """커머스 API의 client_secret은 bcrypt salt로 쓰인다.

    `bcrypt.hashpw(password, client_secret)` 의 두 번째 인자가 salt이므로, 아무
    문자열이나 넣으면 서명 단계에서 ValueError가 나고 HTTP 경로를 못 타본다.
    실제 네이버 secret이 salt 형식인 덕에 운영 코드가 동작한다.
    """
    import bcrypt

    return bcrypt.gensalt().decode("utf-8")


class FakeResponse:
    """httpx.Response 대역 — status_code / json() / text 만 쓴다."""

    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


class FakeClient:
    """`with _commerce_client() as client:` 형태를 흉내내는 컨텍스트 매니저."""

    def __init__(self, response=None, raises=None):
        self._response = response
        self._raises = raises
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        self.calls.append(("post", url, kwargs))
        if self._raises:
            raise self._raises
        return self._response


@pytest.fixture()
def fake_token_client(monkeypatch):
    """토큰 발급 HTTP 호출을 대역으로 바꾼다. 응답을 바꿔 끼울 수 있게 팩토리를 돌려준다."""

    def _install(response=None, raises=None):
        from backend import commerce

        client = FakeClient(response=response, raises=raises)
        monkeypatch.setattr(commerce, "_commerce_client", lambda: client)
        return client

    return _install
