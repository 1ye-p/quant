"""cquant.ml_lab — ML training, validation, and experiment tracking."""

from cquant.ml_lab.base import ModelArtifact, Trainer
from cquant.ml_lab.datasets import MLDataset
from cquant.ml_lab.evaluation import PredictionEvalPanel, evaluate_model_predictions
from cquant.ml_lab.experiments import ExperimentTracker
from cquant.ml_lab.purged_kfold import PurgedKFold
from cquant.ml_lab.selection import (
    CandidateSpec,
    SelectionReport,
    run_model_selection,
    verify_split_isolation,
)
from cquant.ml_lab.trainers.lgbm import LGBMTrainer
from cquant.ml_lab.trainers.xgb import XGBTrainer
from cquant.ml_lab.walk_forward import WalkForwardValidator

__all__ = [
    "ModelArtifact",
    "Trainer",
    "MLDataset",
    "ExperimentTracker",
    "XGBTrainer",
    "LGBMTrainer",
    "PurgedKFold",
    "WalkForwardValidator",
    "CandidateSpec",
    "SelectionReport",
    "run_model_selection",
    "verify_split_isolation",
    "PredictionEvalPanel",
    "evaluate_model_predictions",
]
