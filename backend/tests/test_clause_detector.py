from __future__ import annotations

import logging
from pathlib import Path

import joblib
import numpy as np
import pytest

from app.services.clause_detection import detector as detector_mod
from app.services.clause_detection.detector import (
    MODEL_ARTIFACT_FILES,
    LightweightClauseDetector,
    resolve_candidate_model_dirs,
)


class _DummyVectorizer:
    def __init__(self, n_features: int = 2):
        self.n_features = n_features

    def transform(self, texts):
        return np.array(
            [
                [1.0 if "liability" in t else 0.0, 1.0 if "compete" in t else 0.0][: self.n_features]
                + ([0.0] * max(0, self.n_features - 2))
                for t in texts
            ],
            dtype=float,
        )


class _DummyDecisionClassifier:
    def __init__(self, n_features: int = 2, n_classes: int = 3):
        self.n_features_in_ = n_features
        self.classes_ = np.arange(n_classes)
        self.estimators_ = [object() for _ in range(n_classes)]

    def decision_function(self, X):
        if X.shape[1] != self.n_features_in_:
            raise ValueError(f"X has {X.shape[1]} features, expected {self.n_features_in_}")
        scores = np.full((X.shape[0], len(self.classes_)), -1.0)
        for i in range(X.shape[0]):
            if X[i, 0] > 0:
                scores[i, 0] = 2.0
            if X.shape[1] > 1 and X[i, 1] > 0 and len(self.classes_) > 1:
                scores[i, 1] = 2.0
        return scores


class _DummyProbaListClassifier:
    def __init__(self, n_classes: int = 2):
        self.classes_ = np.arange(n_classes)

    def predict_proba(self, X):
        return [
            np.array([[0.1, 0.9] if (idx == 0 and row[0] > 0) else [0.9, 0.1] for row in X])
            for idx in range(len(self.classes_))
        ]


class _BadVectorizerNoTransform:
    pass


class _BadClassifierNoMethods:
    classes_ = np.arange(2)


def _write_artifacts(target_dir: Path, model, vectorizer, categories):
    target_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, target_dir / "best_model.joblib")
    joblib.dump(vectorizer, target_dir / "tfidf_vectorizer.joblib")
    joblib.dump(categories, target_dir / "clause_categories.joblib")


def test_resolve_candidate_model_dirs_includes_repo_root_regardless_of_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    expected_repo_models = Path(detector_mod.__file__).resolve().parents[4] / "models"
    candidates = resolve_candidate_model_dirs()
    assert candidates[0] == expected_repo_models.resolve()
    assert all(p.is_absolute() for p in candidates)


def test_detector_loads_valid_artifacts_and_runs_cuad_ml_inference(tmp_path, caplog):
    models_dir = tmp_path / "models"
    categories = ["cap_on_liability", "non_compete", "governing_law"]
    _write_artifacts(models_dir, _DummyDecisionClassifier(n_features=2, n_classes=3), _DummyVectorizer(2), categories)

    with caplog.at_level(logging.INFO, logger=detector_mod.__name__):
        det = LightweightClauseDetector(candidate_dirs=[models_dir])

    diag = det.get_diagnostics()
    assert diag["mode"] == "CUAD_ML"
    assert diag["loaded"] is True
    assert diag["model_dir"] == str(models_dir.resolve())
    assert diag["classifier_class"] == "_DummyDecisionClassifier"
    assert diag["categories_count"] == 3
    assert diag["load_error"] is None
    assert "loaded successfully" in caplog.text
    assert "_DummyDecisionClassifier" in caplog.text

    results = det.detect_clauses_in_chunks([
        {"page_number": 1, "section_title": "Section 4", "content": "Limitation of liability applies here."}
    ])
    ml_hits = [r for r in results if r["method"] == "CUAD_ML"]
    assert any(h["category_id"] == "cap_on_liability" for h in ml_hits)


def test_detector_validates_predict_proba_list_and_runs_ml_inference(tmp_path):
    models_dir = tmp_path / "models"
    _write_artifacts(models_dir, _DummyProbaListClassifier(n_classes=2), _DummyVectorizer(2), ["cap_on_liability", "non_compete"])

    det = LightweightClauseDetector(candidate_dirs=[models_dir])
    assert det.get_diagnostics()["mode"] == "CUAD_ML"
    results = det.detect_clauses_in_chunks([
        {"page_number": 2, "content": "Aggregate liability cap shall apply."}
    ])
    assert any(r["method"] == "CUAD_ML" and r["category_id"] == "cap_on_liability" for r in results)


def test_detector_missing_all_artifacts_falls_back_to_heuristic(tmp_path, caplog):
    empty_dir = tmp_path / "empty_models"
    empty_dir.mkdir()

    with caplog.at_level(logging.WARNING, logger=detector_mod.__name__):
        det = LightweightClauseDetector(candidate_dirs=[empty_dir])

    diag = det.get_diagnostics()
    assert diag["mode"] == "HEURISTIC"
    assert diag["loaded"] is False
    assert diag["load_error"]
    assert "not found" in caplog.text

    results = det.detect_clauses_in_chunks([
        {"page_number": 1, "content": "Employee agrees to a non-compete covenant after termination."}
    ])
    assert results
    assert all(r["method"] == "HEURISTIC" for r in results)
    assert any(r["category_id"] == "non_compete" for r in results)


def test_detector_missing_partial_artifacts_falls_back_to_heuristic(tmp_path, caplog):
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    joblib.dump(_DummyDecisionClassifier(2, 2), models_dir / "best_model.joblib")
    joblib.dump(_DummyVectorizer(2), models_dir / "tfidf_vectorizer.joblib")
    # Omit clause_categories.joblib

    with caplog.at_level(logging.WARNING, logger=detector_mod.__name__):
        det = LightweightClauseDetector(candidate_dirs=[models_dir])

    diag = det.get_diagnostics()
    assert diag["mode"] == "HEURISTIC"
    assert diag["loaded"] is False
    assert "clause_categories.joblib" in diag["load_error"]
    assert "Incomplete CUAD model artifacts" in caplog.text


def test_detector_corrupt_artifact_falls_back_to_heuristic(tmp_path, caplog):
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "best_model.joblib").write_bytes(b"corrupt-not-a-pickle")
    joblib.dump(_DummyVectorizer(2), models_dir / "tfidf_vectorizer.joblib")
    joblib.dump(["cap_on_liability"], models_dir / "clause_categories.joblib")

    with caplog.at_level(logging.WARNING, logger=detector_mod.__name__):
        det = LightweightClauseDetector(candidate_dirs=[models_dir])

    diag = det.get_diagnostics()
    assert diag["mode"] == "HEURISTIC"
    assert diag["loaded"] is False
    assert diag["load_error"]

    results = det.detect_clauses_in_chunks([
        {"page_number": 1, "content": "Vendor shall indemnify Customer for third-party claims."}
    ])
    assert any(r["category_id"] == "indemnity" and r["method"] == "HEURISTIC" for r in results)


@pytest.mark.parametrize(
    "model,vectorizer,categories",
    [
        (_DummyDecisionClassifier(2, 2), _BadVectorizerNoTransform(), ["a", "b"]),
        (_BadClassifierNoMethods(), _DummyVectorizer(2), ["a", "b"]),
        (_DummyDecisionClassifier(2, 2), _DummyVectorizer(2), ["a", "b", "c"]),
        (_DummyDecisionClassifier(3, 2), _DummyVectorizer(2), ["a", "b"]),
    ],
)
def test_detector_rejects_incompatible_artifacts_and_falls_back(tmp_path, model, vectorizer, categories):
    models_dir = tmp_path / "models"
    _write_artifacts(models_dir, model, vectorizer, categories)

    det = LightweightClauseDetector(candidate_dirs=[models_dir])
    diag = det.get_diagnostics()
    assert diag["mode"] == "HEURISTIC"
    assert diag["loaded"] is False
    assert det.model is None
    assert det.vectorizer is None
    assert det.categories is None
    assert diag["load_error"]


def test_repo_root_models_discovered_and_status_honest():
    repo_models = resolve_candidate_model_dirs()[0]
    assert repo_models.is_dir()
    for name in MODEL_ARTIFACT_FILES:
        assert (repo_models / name).is_file()

    det = LightweightClauseDetector()
    diag = det.get_diagnostics()
    if diag["loaded"]:
        assert diag["mode"] == "CUAD_ML"
        assert diag["model_dir"] == str(repo_models)
        assert diag["classifier_class"] is not None
        assert diag["categories_count"] == 41
    else:
        assert diag["mode"] == "HEURISTIC"
        assert diag["model_dir"] is None
        assert diag["classifier_class"] is None
        assert diag["load_error"]


@pytest.mark.asyncio
async def test_health_endpoint_exposes_clause_detector_diagnostics():
    from app.main import health_check

    payload = await health_check()
    assert "clause_detector" in payload
    diag = payload["clause_detector"]
    assert diag["mode"] in ("CUAD_ML", "HEURISTIC")
    assert set(diag.keys()) == {
        "mode",
        "loaded",
        "model_dir",
        "classifier_class",
        "categories_count",
        "load_error",
    }
    assert diag == detector_mod.clause_detector.get_diagnostics()
