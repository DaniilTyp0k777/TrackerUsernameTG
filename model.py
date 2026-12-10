"""
model.py — модель P(free): вероятность, что ник свободен в Telegram.

Зачем: раньше на проверку уходили ники с лучшим скором, и большая часть партии
оказывалась занятой (word — 0 свободных из 30). Теперь генератор выдает в 5 раз
больше кандидатов, модель оценивает P(free) каждого, и на проверку идут лучшие
по P(free) x стоимость.

Модель — логистическая регрессия (numpy, без sklearn). Обучается на:
  * name_history — реальные проверки: Available = 1, все остальное (Taken, Fragment,
    Reserved, Invalid) = 0, Error не учитывается;
  * fragment_sales — проданные и аукционные ники: заведомо заняты (= 0, с весом 0.3).

Признаки ника:
  * частотность слов: как часто корни встречаются в корпусе (словари + Fragment), log;
  * число слов (1 / 2), ник — целое словарное слово;
  * длина (и ее квадрат);
  * шаблон сборки: стратегия генератора, редкий корень, «голова»/«хвост» из
    типичных ролей, банальное окончание;
  * taken-rate по корням: сглаженная доля свободных среди проверенных ников с тем же
    корнем (при обучении — leave-one-out, чтобы не подглядывать в свой ответ);
  * совпадение с проданными: сколько ников на Fragment с тем же корнем, корень сам
    продан как ник, ник — часть проданного или наоборот.

Точность проверяется на отложенной выборке (hold-out, 25% истории): accuracy, AUC
и accuracy «всегда занят» для сравнения. Пока данных мало (< MIN_SAMPLES проверок
или < MIN_CLASS ников каждого класса), модель не обучается и P(free) берется из
сглаженной статистики корней (learning.RootStats).

Запуск отдельно:  python model.py   — обучить на истории и показать точность.
"""
from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

import numpy as np

from wordlists import BANAL_SUFFIXES

KINDS = ("evolved", "rare", "market", "themed", "word")
FREE_STATUS = "Available"
IGNORED_STATUSES = {"Error", "Pending", "Checking"}
FRAGMENT_WEIGHT = 0.3        # вес проданных/аукционных ников Fragment в обучении
PRIOR_STRENGTH = 5.0         # сглаживание доли свободных по корню
MIN_SAMPLES = 40             # минимум проверок в истории для обучения
MIN_CLASS = 4                # минимум свободных и занятых
HOLDOUT_SHARE = 0.25
L2 = 0.01
EPOCHS = 600
LEARNING_RATE = 0.2


@dataclass
class Sample:
    username: str
    kind: str
    roots: list[str]
    label: int               # 1 — свободен, 0 — занят
    weight: float = 1.0
    checked: bool = True     # True — реальная проверка, False — ник с Fragment


@dataclass
class ModelReport:
    ready: bool
    n_train: int = 0
    n_test: int = 0
    accuracy: float = 0.0
    baseline: float = 0.0    # accuracy ответа «всегда занят»
    auc: float = 0.0
    free_rate: float = 0.0
    note: str = ""
    n_checked: int = 0       # реальных проверок в name_history (источник обучения)
    n_free: int = 0          # из них свободных
    n_fragment: int = 0      # ников Fragment (заведомо заняты)

    def source(self) -> str:
        return (f"источник: name_history — {self.n_checked} проверок ({self.n_free} свободных), "
                f"Fragment — {self.n_fragment}")

    def text(self) -> str:
        if not self.ready:
            return f"P(free): не рассчитывается — {self.note}; {self.source()}"
        return (f"P(free): логистическая регрессия, hold-out {self.n_test} ников — "
                f"accuracy {self.accuracy:.0%} (всегда «занят»: {self.baseline:.0%}), "
                f"AUC {self.auc:.2f}, обучение на {self.n_train}; {self.source()}")


@dataclass
class Featurizer:
    """Превращает ник в вектор признаков (описание признаков — в начале модуля)."""

    freq: Callable[[str], int]
    fragment_names: Iterable[str] = ()
    segment: Callable[[str], list[str]] = lambda _n: []
    is_rare: Callable[[str], bool] = lambda _r: False
    heads: set[str] = field(default_factory=set)
    tails: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.sold = {re.sub(r"[^a-z]", "", n.lower()) for n in self.fragment_names}
        self.sold_root_count: dict[str, int] = {}
        for name in self.sold:
            for r in set(self.segment(name)):
                self.sold_root_count[r] = self.sold_root_count.get(r, 0) + 1
        self.root_free: dict[str, list[int]] = {}   # корень -> [свободных, всего]
        self.prior = 0.1

    # --- доля свободных по корням ----------------------------------------
    def set_root_rates(self, samples: Iterable[Sample]) -> None:
        self.root_free = {}
        total = free = 0
        for s in samples:
            if not s.checked:
                continue
            total += 1
            free += s.label
            for r in set(s.roots):
                rate = self.root_free.setdefault(r, [0, 0])
                rate[0] += s.label
                rate[1] += 1
        self.prior = (free + 1) / (total + 2) if total else 0.1

    def _root_rate(self, root: str, own_label: Optional[int]) -> float:
        a, t = self.root_free.get(root, (0, 0))
        if own_label is not None and t:          # leave-one-out
            a, t = a - own_label, t - 1
        return (a + PRIOR_STRENGTH * self.prior) / (t + PRIOR_STRENGTH)

    # --- вектор признаков ---------------------------------------------------
    NAMES = ("len", "len2", "single", "two_words", "dict_word", "freq_mean", "freq_max",
             "rare_root", "head_role", "tail_role", "banal_tail",
             "root_rate_min", "root_rate_mean", "sold_roots", "root_is_sold", "near_sold",
             *(f"kind_{k}" for k in KINDS))

    def vector(self, name: str, kind: str, roots: list[str],
               own_label: Optional[int] = None) -> list[float]:
        letters = re.sub(r"[^a-z]", "", name.lower())
        n = len(letters)
        freqs = [math.log1p(self.freq(r)) for r in roots] or [0.0]
        rates = [self._root_rate(r, own_label) for r in roots] or [self.prior]
        logit = lambda p: math.log(p / (1 - p))  # noqa: E731
        sold_roots = sum(self.sold_root_count.get(r, 0) for r in roots)
        near = any(letters != s and (letters in s or (len(s) >= 4 and s in letters))
                   for s in self.sold) if n <= 12 else False
        return [
            (n - 7) / 2, ((n - 7) / 2) ** 2,
            float(len(roots) == 1), float(len(roots) == 2),
            float(len(roots) == 1 and roots[0] == letters),
            sum(freqs) / len(freqs), max(freqs),
            float(any(self.is_rare(r) for r in roots)),
            float(len(roots) >= 2 and roots[0] in self.heads),
            float(len(roots) >= 2 and roots[-1] in self.tails),
            float(len(roots) >= 2 and roots[-1] in BANAL_SUFFIXES),
            logit(min(rates)), sum(logit(r) for r in rates) / len(rates),
            math.log1p(sold_roots), float(any(r in self.sold for r in roots)), float(near),
            *(float(kind == k) for k in KINDS),
        ]


class FreeModel:
    """Логистическая регрессия P(free) с hold-out оценкой и запасной эвристикой."""

    def __init__(self, featurizer: Featurizer,
                 fallback: Optional[Callable[[str, str, list[str]], float]] = None) -> None:
        self.f = featurizer
        self.fallback = fallback
        self.w: Optional[np.ndarray] = None
        self.b = 0.0
        self.mu: Optional[np.ndarray] = None
        self.sd: Optional[np.ndarray] = None
        self.report = ModelReport(False, note="модель не обучена")

    # --- обучение -------------------------------------------------------------
    @staticmethod
    def has_enough(samples: list[Sample]) -> tuple[bool, str]:
        checked = [s for s in samples if s.checked]
        pos = sum(s.label for s in checked)
        neg = len(checked) - pos
        if len(checked) < MIN_SAMPLES or pos < MIN_CLASS or neg < MIN_CLASS:
            return False, (f"мало данных: {len(checked)} проверок, {pos} свободных — "
                           f"нужно {MIN_SAMPLES}+ и {MIN_CLASS}+ каждого класса")
        return True, ""

    def _matrix(self, samples: list[Sample], loo: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        X = np.array([self.f.vector(s.username, s.kind, s.roots, s.label if (loo and s.checked) else None)
                      for s in samples], dtype=float)
        y = np.array([s.label for s in samples], dtype=float)
        sw = np.array([s.weight for s in samples], dtype=float)
        return X, y, sw

    def _fit_arrays(self, X: np.ndarray, y: np.ndarray, sw: np.ndarray, free_rate: float) -> None:
        self.mu = X.mean(axis=0)
        self.sd = X.std(axis=0)
        self.sd[self.sd < 1e-9] = 1.0
        Z = (X - self.mu) / self.sd
        # Балансируем классы (свободных мало), затем возвращаем реальную долю в сдвиг.
        pos_w = sw[y == 1].sum() or 1.0
        neg_w = sw[y == 0].sum() or 1.0
        weights = sw * np.where(y == 1, 0.5 / pos_w, 0.5 / neg_w)
        w = np.zeros(Z.shape[1])
        b = 0.0
        for _ in range(EPOCHS):
            p = 1 / (1 + np.exp(-(Z @ w + b)))
            g = (p - y) * weights
            w -= LEARNING_RATE * (Z.T @ g + L2 * w)
            b -= LEARNING_RATE * g.sum()
        rate = min(max(free_rate, 1e-3), 1 - 1e-3)
        self.w, self.b = w, b + math.log(rate / (1 - rate))

    def fit(self, samples: list[Sample], holdout: float = HOLDOUT_SHARE, seed: int = 7) -> ModelReport:
        ok, note = self.has_enough(samples)
        if not ok:
            self.w = None
            self.report = ModelReport(False, note=note)
            return self.report
        checked = [s for s in samples if s.checked]
        fragment = [s for s in samples if not s.checked]
        rng = random.Random(seed)
        # Стратифицированный hold-out: свободные и занятые делятся в одной пропорции.
        test: list[Sample] = []
        train: list[Sample] = list(fragment)
        for label in (0, 1):
            group = [s for s in checked if s.label == label]
            rng.shuffle(group)
            k = max(1, int(round(len(group) * holdout)))
            test += group[:k]
            train += group[k:]

        # 1) Оценка: доли свободных по корням — только из train (без утечки).
        self.f.set_root_rates(train)
        X, y, sw = self._matrix(train, loo=True)
        train_rate = sum(s.label for s in train if s.checked) / max(1, sum(s.checked for s in train))
        self._fit_arrays(X, y, sw, train_rate)
        probs = [self._predict_vec(self.f.vector(s.username, s.kind, s.roots)) for s in test]
        labels = [s.label for s in test]
        accuracy = sum((p >= 0.5) == bool(lab) for p, lab in zip(probs, labels)) / len(test)
        baseline = sum(lab == 0 for lab in labels) / len(test)
        auc = roc_auc(labels, probs)

        # 2) Рабочая модель: на всех данных.
        self.f.set_root_rates(samples)
        X, y, sw = self._matrix(samples, loo=True)
        free_rate = sum(s.label for s in checked) / len(checked)
        self._fit_arrays(X, y, sw, free_rate)
        self.report = ModelReport(True, len(train), len(test), accuracy, baseline, auc, free_rate)
        return self.report

    # --- предсказание ------------------------------------------------------
    def _predict_vec(self, vec: list[float]) -> float:
        z = (np.array(vec) - self.mu) / self.sd
        return float(1 / (1 + math.exp(-float(z @ self.w + self.b))))

    def predict(self, name: str, kind: str, roots: list[str]) -> Optional[float]:
        """
        P(free) или None, если модель не обучена (мало истории) и запасной функции нет:
        прогноз не придумываем — main.py ранжирует такие ники по стоимости и скору.
        """
        if self.w is None:
            return self.fallback(name, kind, roots) if self.fallback else None
        return self._predict_vec(self.f.vector(name, kind, roots))

    def top_features(self, n: int = 5) -> list[tuple[str, float]]:
        """Самые весомые признаки (для отчета): + — чаще свободен, − — чаще занят."""
        if self.w is None:
            return []
        pairs = sorted(zip(Featurizer.NAMES, self.w), key=lambda x: -abs(x[1]))
        return [(k, round(float(v), 2)) for k, v in pairs[:n]]


def roc_auc(labels: list[int], scores: list[float]) -> float:
    """AUC через ранги (Манн — Уитни); 0.5 — если в выборке один класс."""
    pos = [s for s, lab in zip(scores, labels) if lab]
    neg = [s for s, lab in zip(scores, labels) if not lab]
    if not pos or not neg:
        return 0.5
    wins = sum(1.0 if p > q else 0.5 if p == q else 0.0 for p in pos for q in neg)
    return wins / (len(pos) * len(neg))


def samples_from_history(rows: Iterable[tuple[str, str, str, str]],
                         fragment_names: Iterable[str],
                         roots_of: Callable[[str], list[str]]) -> list[Sample]:
    """
    rows — (username, kind, roots '+', status) из NameHistory.training_rows();
    fragment_names — проданные/аукционные ники (обучающие «занятые» примеры).
    """
    samples: list[Sample] = []
    seen: set[str] = set()
    for name, kind, roots, status in rows:
        if status in IGNORED_STATUSES:
            continue
        parts = [r for r in (roots or "").split("+") if r] or roots_of(name)
        samples.append(Sample(name, kind or "?", parts, int(status == FREE_STATUS)))
        seen.add(name)
    for name in fragment_names:
        name = name.lower()
        if name not in seen and name.isalpha():
            samples.append(Sample(name, "fragment", roots_of(name), 0, FRAGMENT_WEIGHT, checked=False))
    return samples


def build_model(history, db, analyzer, qfilter, fallback=None) -> FreeModel:
    """Модель на текущих данных: history — NameHistory, db — FragmentDB, analyzer, qfilter."""
    names = list(db.dataframe()["username"]) if db is not None else []
    counts = dict(analyzer.root_counts)      # снимок: частоты не меняются между обучением и прогнозом
    featurizer = Featurizer(
        freq=lambda r: counts.get(r, 0),
        fragment_names=names,
        segment=lambda n: analyzer.segment(n)[0],
        is_rare=lambda r: analyzer.category.get(r, "other") in _rare(),
        heads=getattr(qfilter, "heads", set()),
        tails=getattr(qfilter, "tails", set()),
    )
    model = FreeModel(featurizer, fallback)
    samples = samples_from_history(history.training_rows(), names, qfilter.roots)
    report = model.fit(samples)
    checked = [x for x in samples if x.checked]
    report.n_checked, report.n_free = len(checked), sum(x.label for x in checked)
    report.n_fragment = len(samples) - len(checked)
    return model


def _rare() -> tuple[str, ...]:
    from wordlists import RARE_CATEGORIES
    return RARE_CATEGORIES


if __name__ == "__main__":
    from analyzer import Analyzer
    from config import load_config
    from fragment_data import FragmentDB
    from learning import NameHistory, QualityFilter

    cfg = load_config("config.json")
    db = FragmentDB(cfg.db_path, cfg.dictionary_dir)
    print(db.ensure_data(cfg.fragment_data_dir))
    an = Analyzer(db)
    qf = QualityFilter(an.segment, lambda r: an.category.get(r, "other"),
                       db.sold()["username"], split2=an.split2)
    m = build_model(NameHistory(cfg.db_path), db, an, qf)
    print(m.report.text())
    for feat, weight in m.top_features(8):
        print(f"  {feat:16} {weight:+.2f}")
