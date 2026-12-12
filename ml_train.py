# -*- coding: utf-8 -*-
"""ML 모호 수사 후보 탐지 모델 학습.

실제 라벨(labels_merged.csv) + 합성 문구(ml_synthetic.py)로
word+char TF-IDF union + LogisticRegression 모델을 ml_model.joblib에 저장한다.
업체 분리 평가 결과는 D:\\greenwashing_ml\\vendor_split_report.md 참고.
"""
import csv
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import FeatureUnion, Pipeline
import joblib

import ml_synthetic

KST = timezone(timedelta(hours=9))
BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LABELS = r"D:\greenwashing_ml\labels_merged.csv"


def build_pipeline():
    feats = FeatureUnion([
        ("word", TfidfVectorizer(lowercase=True, ngram_range=(1, 2), min_df=2,
                                 max_features=20000, sublinear_tf=True)),
        ("char", TfidfVectorizer(lowercase=True, analyzer="char_wb",
                                 ngram_range=(3, 5), min_df=2,
                                 max_features=20000, sublinear_tf=True)),
    ])
    return Pipeline([
        ("feats", feats),
        ("clf", LogisticRegression(max_iter=1000, class_weight="balanced",
                                   C=1.0, solver="liblinear")),
    ])


def main():
    labels_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_LABELS
    model_path = sys.argv[2] if len(sys.argv) > 2 else os.path.join(BASE, "ml_model.joblib")
    with open(labels_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    real_texts = [(r.get("phrase") or "").strip() for r in rows]
    real_y = [int((r.get("label") or "0").strip()) for r in rows]
    synthetic = ml_synthetic.generate_synthetic(real_texts)
    X = real_texts + [s["phrase"] for s in synthetic]
    y = real_y + [s["label"] for s in synthetic]

    pipe = build_pipeline()
    pipe.fit(X, y)
    joblib.dump(pipe, model_path)

    info = {
        "trained_at": datetime.now(KST).isoformat(timespec="seconds"),
        "labels_path": labels_path,
        "n_real": len(real_texts),
        "n_real_positive": sum(real_y),
        "n_synthetic": len(synthetic),
        "n_synthetic_positive": sum(s["label"] for s in synthetic),
        "features": "word TF-IDF(1-2) + char_wb TF-IDF(3-5) union",
        "classifier": "LogisticRegression(class_weight=balanced, C=1.0)",
        "threshold": 0.5,
        "model_path": os.path.basename(model_path),
        "model_bytes": os.path.getsize(model_path),
    }
    info_path = os.path.join(BASE, "ml_model_info.json")
    with open(info_path, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
