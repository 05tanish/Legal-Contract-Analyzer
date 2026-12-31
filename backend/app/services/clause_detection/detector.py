import os
import re
import string
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional
import numpy as np

logger = logging.getLogger(__name__)

MODEL_ARTIFACT_FILES = (
    "best_model.joblib",
    "tfidf_vectorizer.joblib",
    "clause_categories.joblib",
)


def resolve_candidate_model_dirs() -> List[Path]:
    """Resolve candidate CUAD model directories relative to this module, not CWD."""
    module_path = Path(__file__).resolve()
    # backend/app/services/clause_detection/detector.py -> parents[4] is repository root
    repo_root = module_path.parents[4] if len(module_path.parents) > 4 else module_path.parents[-1]
    backend_dir = module_path.parents[3] if len(module_path.parents) > 3 else repo_root
    app_dir = module_path.parents[2] if len(module_path.parents) > 2 else backend_dir

    candidates = [
        repo_root / "models",
        backend_dir / "models",
        app_dir / "models",
    ]
    unique: List[Path] = []
    seen = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return unique


def _extract_categories(cats_data: Any) -> np.ndarray:
    """Normalize loaded category labels into a non-empty 1D numpy array."""
    if hasattr(cats_data, "classes_"):
        raw = cats_data.classes_
    elif isinstance(cats_data, (list, tuple, np.ndarray)):
        raw = cats_data
    else:
        raise TypeError(f"Unsupported category label mapping type: {type(cats_data).__name__}")
    categories = np.array(raw)
    if categories.ndim != 1 or len(categories) == 0:
        raise ValueError("Category label mapping must be a non-empty 1D sequence")
    return categories


def _validate_model_artifacts(model: Any, vectorizer: Any, categories: np.ndarray) -> None:
    """Validate required methods and output cardinality against category labels."""
    if not callable(getattr(vectorizer, "transform", None)):
        raise TypeError("TF-IDF vectorizer is missing callable transform()")

    has_decision = callable(getattr(model, "decision_function", None))
    has_proba = callable(getattr(model, "predict_proba", None))
    has_predict = callable(getattr(model, "predict", None))
    if not (has_decision or has_proba or has_predict):
        raise TypeError(
            "Classifier is missing required inference method (decision_function, predict_proba, or predict)"
        )

    expected_count = len(categories)
    if hasattr(model, "estimators_") and getattr(model, "estimators_") is not None:
        if len(model.estimators_) != expected_count:
            raise ValueError(
                f"Classifier estimator count ({len(model.estimators_)}) does not match categories ({expected_count})"
            )
    if hasattr(model, "classes_") and getattr(model, "classes_") is not None:
        classes = model.classes_
        if len(classes) != expected_count:
            raise ValueError(
                f"Classifier class count ({len(classes)}) does not match categories ({expected_count})"
            )
    elif hasattr(model, "n_outputs_"):
        if int(model.n_outputs_) != expected_count:
            raise ValueError(
                f"Classifier output count ({int(model.n_outputs_)}) does not match categories ({expected_count})"
            )

    # Probe with an empty string (no contract text) to confirm vectorizer/classifier
    # feature compatibility and actual predicted class dimension at load time.
    X_probe = vectorizer.transform([""])
    if has_decision:
        probe_out = model.decision_function(X_probe)
    elif has_proba:
        probe_out = model.predict_proba(X_probe)
    else:
        probe_out = model.predict(X_probe)

    if has_proba and not has_decision and isinstance(probe_out, list):
        actual_count = len(probe_out)
    else:
        probe_arr = np.asarray(probe_out)
        if probe_arr.ndim != 2 or probe_arr.shape[0] != 1:
            raise ValueError(
                f"Classifier output shape {probe_arr.shape} is incompatible with multi-label inference"
            )
        actual_count = probe_arr.shape[1]

    if actual_count != expected_count:
        raise ValueError(
            f"Classifier predicted output count ({actual_count}) does not match categories ({expected_count})"
        )

def preprocess_text(text: str) -> str:
    """Cleans legal text matching CUAD ML training logic."""
    if not isinstance(text, str):
        return ""
    text = text.lower()
    text = re.sub(r'<[^>]+>', '', text)
    text = text.translate(str.maketrans(string.punctuation, ' ' * len(string.punctuation)))
    text = re.sub(r'\s+', ' ', text).strip()
    return text

# Mapping of CUAD category identifiers to human-readable names and risk profiles
CATEGORY_METADATA = {
    "cap_on_liability": {
        "title": "Cap on Liability",
        "severity": "HIGH",
        "description": "Sets a monetary maximum on liability for breaches."
    },
    "uncapped_liability": {
        "title": "Uncapped Liability",
        "severity": "CRITICAL",
        "description": "Exposes parties to unlimited damages without financial ceiling."
    },
    "governing_law": {
        "title": "Governing Law & Jurisdiction",
        "severity": "MEDIUM",
        "description": "Specifies governing statutory framework and competent courts."
    },
    "non_compete": {
        "title": "Non-Compete / Restraint of Trade",
        "severity": "CRITICAL",
        "description": "Restricts commercial or employment activities (void under Section 27 Indian Contract Act)."
    },
    "termination_for_convenience": {
        "title": "Termination for Convenience",
        "severity": "MEDIUM",
        "description": "Allows unilateral cancellation of the contract without breach."
    },
    "liquidated_damages": {
        "title": "Liquidated Damages / Penalty",
        "severity": "HIGH",
        "description": "Pre-estimates contractual damages (governed by Section 74 Indian Contract Act)."
    },
    "ip_ownership_assignment": {
        "title": "Intellectual Property Assignment",
        "severity": "HIGH",
        "description": "Transfers ownership rights of created works or patents."
    },
    "anti_assignment": {
        "title": "Anti-Assignment Clause",
        "severity": "LOW",
        "description": "Prohibits delegation or transfer of contract rights without prior written consent."
    },
    "audit_rights": {
        "title": "Audit & Inspection Rights",
        "severity": "MEDIUM",
        "description": "Grants rights to inspect books, facilities, or records."
    },
    "no_solicit_of_employees": {
        "title": "Non-Solicitation of Personnel",
        "severity": "MEDIUM",
        "description": "Restricts recruitment of employees or contractors."
    },
    "notice_period_to_terminate_renewal": {
        "title": "Notice Period for Renewal / Termination",
        "severity": "MEDIUM",
        "description": "Mandatory prior notice timeline before termination or renewal."
    },
    "confidentiality": {
        "title": "Confidential Information & Non-Disclosure",
        "severity": "MEDIUM",
        "description": "Obligations to maintain confidentiality of proprietary assets."
    },
    "indemnity": {
        "title": "Indemnification & Hold Harmless",
        "severity": "HIGH",
        "description": "Compensates for losses, liabilities, and legal defense costs."
    },
    "dispute_resolution": {
        "title": "Dispute Resolution & Arbitration",
        "severity": "MEDIUM",
        "description": "Establishes mediation, conciliation, or arbitration procedures."
    }
}

# Rule-based fallback keywords for zero-shot clause identification
HEURISTIC_PATTERNS = {
    "non_compete": re.compile(r'\b(restraint of trade|non[- ]compete|covenants? not to compete|shall not engage in any competing)\b', re.IGNORECASE),
    "cap_on_liability": re.compile(r'\b(aggregate liability shall not exceed|limitation of liability|maximum liability|cap on liability)\b', re.IGNORECASE),
    "uncapped_liability": re.compile(r'\b(unlimited liability|no limitation of liability shall apply|uncapped liability)\b', re.IGNORECASE),
    "indemnity": re.compile(r'\b(indemnify|hold harmless|defend and hold harmless|indemnification)\b', re.IGNORECASE),
    "confidentiality": re.compile(r'\b(confidential information|non[- ]disclosure|proprietary information|keep secret)\b', re.IGNORECASE),
    "governing_law": re.compile(r'\b(governed by the laws of|jurisdiction of the courts of|governing law)\b', re.IGNORECASE),
    "termination_for_convenience": re.compile(r'\b(terminate this agreement for any reason|terminate without cause|termination for convenience)\b', re.IGNORECASE),
    "liquidated_damages": re.compile(r'\b(liquidated damages|agreed sum of damages|penalty for delay)\b', re.IGNORECASE),
    "ip_ownership_assignment": re.compile(r'\b(intellectual property rights|work made for hire|assigns all right, title and interest)\b', re.IGNORECASE),
    "dispute_resolution": re.compile(r'\b(arbitration and conciliation act|arbitration|dispute resolution|amicable settlement)\b', re.IGNORECASE),
}

class LightweightClauseDetector:
    def __init__(self, candidate_dirs: Optional[List[Path]] = None):
        self.model = None
        self.vectorizer = None
        self.categories = None
        self._is_loaded = False
        self.model_dir: Optional[str] = None
        self.classifier_class: Optional[str] = None
        self.load_error: Optional[str] = None
        self._candidate_dirs = (
            [Path(d).resolve() for d in candidate_dirs]
            if candidate_dirs is not None
            else resolve_candidate_model_dirs()
        )
        self._load_model()

    def get_diagnostics(self) -> Dict[str, Any]:
        """Return safe diagnostic status distinguishing CUAD_ML from HEURISTIC mode."""
        return {
            "mode": "CUAD_ML" if self._is_loaded else "HEURISTIC",
            "loaded": self._is_loaded,
            "model_dir": self.model_dir,
            "classifier_class": self.classifier_class,
            "categories_count": int(len(self.categories)) if self.categories is not None else 0,
            "load_error": None if self._is_loaded else self.load_error,
        }

    def _load_model(self):
        """Attempts to discover, load, and validate pre-trained CUAD model artifacts."""
        self.model = None
        self.vectorizer = None
        self.categories = None
        self._is_loaded = False
        self.model_dir = None
        self.classifier_class = None
        self.load_error = None

        last_error: Optional[str] = None
        found_any_artifact = False

        try:
            import joblib
        except Exception as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning(
                "CUAD clause detector unavailable (%s). Using heuristic detector.",
                self.load_error,
                extra={"stage": "clause_detector_load", "outcome": "error", "error_class": type(exc).__name__},
            )
            return

        for c_dir in self._candidate_dirs:
            model_p, vec_p, cat_p = (c_dir / name for name in MODEL_ARTIFACT_FILES)
            existing = [p.name for p in (model_p, vec_p, cat_p) if p.is_file()]
            if not existing:
                continue

            found_any_artifact = True
            missing = [p.name for p in (model_p, vec_p, cat_p) if not p.is_file()]
            if missing:
                last_error = f"Missing artifact files in {c_dir}: {', '.join(missing)}"
                logger.warning(
                    "Incomplete CUAD model artifacts in %s (missing: %s). Checking remaining candidates.",
                    c_dir,
                    ", ".join(missing),
                    extra={"stage": "clause_detector_load", "outcome": "error", "error_class": "FileNotFoundError"},
                )
                continue

            try:
                model = joblib.load(model_p)
                vectorizer = joblib.load(vec_p)
                cats_data = joblib.load(cat_p)
                categories = _extract_categories(cats_data)
                _validate_model_artifacts(model, vectorizer, categories)

                self.model = model
                self.vectorizer = vectorizer
                self.categories = categories
                self._is_loaded = True
                self.model_dir = str(c_dir)
                self.classifier_class = type(model).__name__
                self.load_error = None
                logger.info(
                    "CUAD clause detector loaded successfully (dir=%s, classifier=%s, categories=%d, mode=CUAD_ML).",
                    self.model_dir,
                    self.classifier_class,
                    len(self.categories),
                    extra={
                        "stage": "clause_detector_load",
                        "outcome": "ok",
                        "model": self.classifier_class,
                        "item_count": len(self.categories),
                    },
                )
                return
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning(
                    "Could not load CUAD clause model from %s (%s). Falling back to heuristic detector.",
                    c_dir,
                    last_error,
                    extra={
                        "stage": "clause_detector_load",
                        "outcome": "error",
                        "error_class": type(exc).__name__,
                    },
                )

        if not found_any_artifact:
            searched = ", ".join(str(d) for d in self._candidate_dirs)
            self.load_error = f"Model artifacts not found (searched: {searched})"[:200]
            logger.warning(
                "CUAD model artifacts not found in candidate directories (%s). Using heuristic detector.",
                searched,
                extra={"stage": "clause_detector_load", "outcome": "skipped"},
            )
        else:
            self.load_error = last_error or "Unable to load valid CUAD model artifacts"

    def detect_clauses_in_chunks(self, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Fast, lightweight clause identification over document chunks.
        Suitable for Guest users without executing full LangGraph multi-agent redlining.
        """
        if not chunks:
            return []

        results = []
        seen_keys = set()

        # 1. Try ML model if loaded
        if self._is_loaded and self.model is not None and self.vectorizer is not None:
            try:
                raw_texts = [c.get("content", "") for c in chunks]
                cleaned = [preprocess_text(t) for t in raw_texts]
                X = self.vectorizer.transform(cleaned)

                predictions_matrix = None
                if hasattr(self.model, "decision_function"):
                    scores = self.model.decision_function(X)
                    predictions_matrix = scores > 0
                elif hasattr(self.model, "predict_proba"):
                    probas = self.model.predict_proba(X)
                    if isinstance(probas, list):
                        predictions_matrix = np.array([p[:, 1] for p in probas]).T >= 0.45
                    else:
                        predictions_matrix = probas >= 0.45
                else:
                    predictions_matrix = self.model.predict(X)

                for i, chunk in enumerate(chunks):
                    row_mask = np.array(predictions_matrix[i], dtype=bool)
                    detected_cats = self.categories[row_mask].tolist() if self.categories is not None else []
                    
                    for raw_cat in detected_cats:
                        meta = CATEGORY_METADATA.get(raw_cat, {
                            "title": raw_cat.replace("_", " ").title(),
                            "severity": "MEDIUM",
                            "description": f"Standard {raw_cat.replace('_', ' ')} provision."
                        })
                        snippet = chunk.get("content", "")[:250].strip() + ("..." if len(chunk.get("content", "")) > 250 else "")
                        dedup_key = (chunk.get("page_number", 1), raw_cat)
                        if dedup_key not in seen_keys:
                            seen_keys.add(dedup_key)
                            results.append({
                                "category_id": raw_cat,
                                "category_title": meta["title"],
                                "severity": meta["severity"],
                                "description": meta["description"],
                                "page_number": chunk.get("page_number", 1),
                                "section_title": chunk.get("section_title") or f"Page {chunk.get('page_number', 1)} Clause",
                                "snippet": snippet,
                                "method": "CUAD_ML"
                            })
            except Exception as e:
                logger.warning(f"CUAD inference encountered error: {e}. Falling back to heuristics.")

        # 2. Heuristic supplement / fallback to guarantee comprehensive coverage
        for chunk in chunks:
            content = chunk.get("content", "")
            for raw_cat, pattern in HEURISTIC_PATTERNS.items():
                match = pattern.search(content)
                if match:
                    dedup_key = (chunk.get("page_number", 1), raw_cat)
                    if dedup_key not in seen_keys:
                        seen_keys.add(dedup_key)
                        meta = CATEGORY_METADATA.get(raw_cat, {
                            "title": raw_cat.replace("_", " ").title(),
                            "severity": "MEDIUM",
                            "description": f"Standard {raw_cat.replace('_', ' ')} provision."
                        })
                        start = max(0, match.start() - 40)
                        end = min(len(content), match.end() + 180)
                        snippet = ("..." if start > 0 else "") + content[start:end].strip() + ("..." if end < len(content) else "")
                        results.append({
                            "category_id": raw_cat,
                            "category_title": meta["title"],
                            "severity": meta["severity"],
                            "description": meta["description"],
                            "page_number": chunk.get("page_number", 1),
                            "section_title": chunk.get("section_title") or f"Page {chunk.get('page_number', 1)} Clause",
                            "snippet": snippet,
                            "method": "HEURISTIC"
                        })

        # Sort results by page number then severity (CRITICAL, HIGH, MEDIUM, LOW)
        severity_rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
        results.sort(key=lambda x: (x.get("page_number", 1), severity_rank.get(x.get("severity", "MEDIUM"), 2)))
        return results

clause_detector = LightweightClauseDetector()

