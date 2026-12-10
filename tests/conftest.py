"""Общие фикстуры: запуск из корня репозитория (словари лежат в dictionaries/)."""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _repo_cwd(monkeypatch):
    monkeypatch.chdir(ROOT)


@pytest.fixture(scope="session")
def analyzer():
    os.chdir(ROOT)
    from analyzer import Analyzer
    return Analyzer()


@pytest.fixture
def quality(analyzer):
    from learning import QualityFilter
    return QualityFilter(segment=analyzer.segment,
                         category=lambda r: analyzer.category.get(r, "other"),
                         sold_names=["paybox"])
