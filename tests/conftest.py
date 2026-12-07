import pytest

from app import db
from app.config import settings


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
