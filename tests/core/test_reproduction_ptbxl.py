"""PTB-XL reproduction tests using synthetic ECG words and random tiny weights."""

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import numpy as np
import torch

from pyhealth.datasets import create_sample_dataset, get_dataloader
from pyhealth.models import HeartLang, LogisticRegression
from pyhealth.reproductions import Reproduction, load_experiment
from pyhealth.reproductions.__main__ import main
from pyhealth.reproductions.ptbxl import (
    LABELS,
    FrozenProbe,
    PTBXLFolds,
    read_folds,
    schedule,
)
from pyhealth.trainer import get_metrics_fn

EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "leaderboard/research/rq5/heartlang_ptbxl.yaml"
)


class TestPTBXLReproduction(unittest.TestCase):
    def test_portable_plan(self):
        experiment = load_experiment(EXAMPLE)
        with patch.object(HeartLang, "__init__") as build:
            plan = Reproduction(experiment).plan()
            build.assert_not_called()
        self.assertEqual(plan["training"]["trainer"]["monitor"], "roc_auc_macro")
        self.assertEqual(plan["training"]["trainer"]["monitor_criterion"], "max")
        self.assertEqual(plan["training"]["epochs"], 100)
        self.assertEqual(plan["training"]["warmup_epochs"], 10)
        self.assertEqual(plan["training"]["batch_size"], 256)
        self.assertEqual(
            plan["models"][0]["params"], {"pretrained": True, "freeze_backbone": True}
        )
        self.assertNotIn("pretrained", plan["models"][1].get("params", {}))
        self.assertEqual(plan["split"]["params"], {"seeds": [0]})
        experiment.baseline.model = "gru"
        with self.assertRaisesRegex(ValueError, "logistic_regression"):
            Reproduction(experiment)

    def test_smoke_isolation(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main([str(EXAMPLE), "--smoke-test", "--export"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ptbxl_database.csv").write_text("patient_id,strat_fold\n1,1\n")
            with self.assertRaisesRegex(ValueError, "original PTB-XL"):
                Reproduction(load_experiment(EXAMPLE)).run(
                    data_root=root, output_dir=root / "runs"
                )

    def test_official_folds_ignore_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metadata.csv"
            path.write_text("patient_id,strat_fold\n1.0,1\n1.0,1\n2,8\n3,9\n4,10\n")
            folds = read_folds(path)
            patients = {"1": [0, 3], "2": [2], "3": [1], "4": [4]}
            for seed in (0, 42):
                split = PTBXLFolds(folds=folds, seed=seed)
                self.assertEqual(
                    [x.tolist() for x in split.split_indices(patients)],
                    [[0, 2, 3], [1], [4]],
                )
            path.write_text("patient_id,strat_fold\n1.0,1\n1,10\n")
            with self.assertRaisesRegex(ValueError, "conflicting"):
                read_folds(path)

    def test_lr_schedule(self):
        self.assertEqual(schedule(0, 100, 10, 0.005, 0.00001), 0)
        self.assertEqual(schedule(9, 100, 10, 0.005, 0.00001), 0.005)
        self.assertAlmostEqual(schedule(10, 100, 10, 0.005, 0.00001), 0.005)
        self.assertAlmostEqual(schedule(55, 100, 10, 0.005, 0.00001), 0.002505)

    def test_same_labels_and_cached_features(self):
        rng = np.random.default_rng(0)
        dataset = create_sample_dataset(
            [
                {
                    "patient_id": str(i),
                    "ecg_sentence": rng.normal(size=(8, 16)).astype(np.float32),
                    "lead_ids": np.arange(8) + 1,
                    "time_ids": np.arange(8) + 1,
                    "labels": [label],
                }
                for i, label in enumerate(LABELS)
            ],
            input_schema={
                "ecg_sentence": "tensor",
                "lead_ids": "tensor",
                "time_ids": "tensor",
            },
            output_schema={"labels": "multilabel"},
        )
        probe = FrozenProbe(
            dataset,
            pretrained=False,
            freeze_backbone=True,
            seq_len=8,
            token_len=16,
            embed_dim=32,
            depth=1,
            heads=2,
            dim_head=8,
            mlp_dim=64,
        ).train()
        self.assertFalse(probe.backbone.training)
        batch = next(iter(get_dataloader(dataset, 5)))
        live = probe(**batch)
        cached = probe(cached_cls=live["embed"], labels=batch["labels"])
        torch.testing.assert_close(live["logit"], cached["logit"])
        baseline = LogisticRegression(dataset)(**batch)
        for output in (live, baseline):
            torch.testing.assert_close(output["y_true"], torch.eye(5))
            scores = get_metrics_fn("multilabel")(
                output["y_true"].numpy(),
                output["y_prob"].detach().numpy(),
                metrics=["roc_auc_macro"],
            )
            self.assertTrue(np.isfinite(scores["roc_auc_macro"]))
