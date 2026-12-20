import os

os.environ.setdefault("NAVER_SEARCH", "1")  # 기존 테스트는 네이버 검색이 켜진 상태를 가정

import pytest  # noqa: E402

from app import db  # noqa: E402
from app.config import settings  # noqa: E402


@pytest.fixture
def setting():
    """frozen settings 값을 테스트 동안만 바꾼다."""
    saved = {}

    def _set(**kw):
        for k, v in kw.items():
            saved.setdefault(k, getattr(settings, k))
            object.__setattr__(settings, k, v)

    yield _set
    for k, v in saved.items():
        object.__setattr__(settings, k, v)


@pytest.fixture
def data_dir(tmp_path, setting):
    setting(data_dir=str(tmp_path / "data"))
    db.reset_for_tests()
    yield tmp_path / "data"
    db.reset_for_tests()
