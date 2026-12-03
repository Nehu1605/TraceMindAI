"""Optional supervised model for customer churn, ONLY for when real labelled customer history exists.

TraceMind's built-in "Customer Impact & Risk Analysis" (churn.py) is an experience heuristic and is NOT trained. This
module is the honest path to a trained model: it compares Logistic Regression, Random Forest and (if installed) XGBoost
on a TIME-ORDERED split (train on the past, test on the future) so evaluation periods never leak into training, refuses
label-like features, and reports held-out precision / recall / F1 / ROC-AUC with the sample sizes and limitations.
Requires scikit-learn (optional dependency); raises a clear error if it is missing.
"""
from __future__ import annotations
import hashlib
import hmac

LEAKY = ("churn", "label", "cancel", "target", "outcome", "terminated", "unsubscribed")


def pseudonymize(customer_id: str, salt: str) -> str:
    """Stable pseudonym so the model/report never carries raw customer identifiers."""
    return "c_" + hmac.new(salt.encode(), str(customer_id).encode(), hashlib.sha256).hexdigest()[:12]


def leakage_check(rows: list[dict], features: list[str], label_key: str, feature_end_key: str | None = None,
                  label_time_key: str | None = None):
    bad = [f for f in features if any(w in f.lower() for w in LEAKY) or f == label_key]
    if bad:
        raise ValueError(f"features {bad} look like the label or outcome (leakage); remove them")
    if feature_end_key and label_time_key:
        late = [r for r in rows if r[feature_end_key] >= r[label_time_key]]
        if late:
            raise ValueError(f"{len(late)} row(s) have features computed up to/after the label time (leakage)")


def compare_models(rows: list[dict], features: list[str], label_key: str = "churned", time_key: str = "observed_at",
                   test_fraction: float = 0.3, seed: int = 11, feature_end_key: str | None = None,
                   label_time_key: str | None = None) -> dict:
    try:
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import f1_score, precision_score, recall_score, roc_auc_score
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
    except ImportError as e:
        raise RuntimeError("scikit-learn is required for model comparison (pip install scikit-learn)") from e
    leakage_check(rows, features, label_key, feature_end_key, label_time_key)
    rows = sorted(rows, key=lambda r: r[time_key])
    if len(rows) < 40:
        raise ValueError(f"need at least 40 labelled rows for a meaningful held-out evaluation, have {len(rows)}")
    cut = int(len(rows) * (1 - test_fraction))
    tr, te = rows[:cut], rows[cut:]
    ytr, yte = [int(r[label_key]) for r in tr], [int(r[label_key]) for r in te]
    if len(set(ytr)) < 2 or len(set(yte)) < 2:
        raise ValueError("train and test periods must each contain both classes")
    Xtr = [[float(r[f]) for f in features] for r in tr]
    Xte = [[float(r[f]) for f in features] for r in te]
    models = {"logistic_regression": make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000, class_weight="balanced")),
              "random_forest": RandomForestClassifier(n_estimators=200, random_state=seed, class_weight="balanced", min_samples_leaf=3)}
    notes = []
    try:
        from xgboost import XGBClassifier
        models["xgboost"] = XGBClassifier(n_estimators=150, max_depth=3, learning_rate=0.1, random_state=seed, eval_metric="logloss")
    except ImportError:
        notes.append("xgboost not installed - not evaluated")
    out = {}
    for name, m in models.items():
        m.fit(Xtr, ytr)
        pred = m.predict(Xte)
        proba = m.predict_proba(Xte)[:, 1]
        out[name] = {"precision": round(precision_score(yte, pred, zero_division=0), 3), "recall": round(recall_score(yte, pred, zero_division=0), 3),
                     "f1": round(f1_score(yte, pred, zero_division=0), 3), "roc_auc": round(roc_auc_score(yte, proba), 3)}
    return {"split": "time-ordered (train = earlier rows, test = later rows)", "n_train": len(tr), "n_test": len(te),
            "positive_rate_train": round(sum(ytr) / len(ytr), 3), "positive_rate_test": round(sum(yte) / len(yte), 3),
            "features": features, "results": out, "notes": notes,
            "best_by_f1": max(out, key=lambda k: out[k]["f1"]),
            "limitations": ["Small samples give wide uncertainty; AUC on <100 test rows is not stable.",
                            "Telemetry-only features cannot see billing, contract or competitor effects.",
                            "Re-evaluate on a later period before trusting any model in production."]}
