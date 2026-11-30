import os
import shutil

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def pool_home(tmp_path, monkeypatch):
    """저장소 conf/ 를 복사한 작업 위치 (OKESTRO_POOL_HOME). 결과·로그가 저장소에 남지 않는다."""
    shutil.copytree(os.path.join(REPO, "conf"), tmp_path / "conf")
    monkeypatch.setenv("OKESTRO_POOL_HOME", str(tmp_path))
    monkeypatch.delenv("POOL_MODE", raising=False)
    return tmp_path
