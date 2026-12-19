"""PTB-XL Super diagnostic linear probe with the official patient folds."""

import csv
import hashlib
import math
from pathlib import Path

import numpy as np
import torch

from pyhealth.datasets import Split, get_dataloader
from pyhealth.datasets.ptbxl import format_patient_id
from pyhealth.models.heartlang import HF_CHECKPOINT, HF_REPO_ID, HF_REVISION, HeartLang

LABELS = ("CD", "HYP", "MI", "NORM", "STTC")
DATABASE_SHA256 = "7600de9c1b27d181d850b3c6038a35d7c3ddb6bb33b702e3a20252a6859d216b"


class PTBXLFolds(Split):
    """Use one assignment for all optimization seeds, including processor fitting."""

    def __init__(self, *, folds: dict[str, int], seed: int):
        self.folds = folds

    def split_indices(self, patient_to_index):
        parts = [[], [], []]
        for patient, indices in patient_to_index.items():
            fold = self.folds[patient]
            parts[max(0, fold - 8)].extend(indices)
        if not all(parts):
            raise ValueError(
                "PTB-XL needs labeled samples in train, validation and test"
            )
        return [np.array(sorted(part), dtype=np.int64) for part in parts]

    def to_dict(self):
        # Only written to the private processor cache, never the public plan.
        return {"kind": "ptbxl", "folds": self.folds}


def read_folds(path: Path) -> dict[str, int]:
    folds = {}
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            patient = format_patient_id(row["patient_id"])
            fold = int(row["strat_fold"])
            if not 1 <= fold <= 10 or folds.setdefault(patient, fold) != fold:
                raise ValueError("Invalid or conflicting PTB-XL patient folds")
    return folds


def configure(task: dict, smoke: bool) -> None:
    """Set the shared schedule from the authors' 12-lead linear probe script."""
    task["task"]["dataset"]["sampling_rate"] = 100
    task["task"]["params"] = {"label_set": "superdiagnostic"}
    task["models"][0]["params"] = {"freeze_backbone": True, "pretrained": True}
    task["protocol"] = {
        "name": "HeartLang PTBXL-Super",
        "smoke_test": smoke,
        "labels": list(LABELS),
        "train_folds": list(range(1, 9)),
        "validation_fold": 9,
        "test_fold": 10,
        "backbone": {
            "repo": HF_REPO_ID,
            "revision": HF_REVISION,
            "file": HF_CHECKPOINT,
        },
    }
    task["training"].update(
        {
            "epochs": 2 if smoke else 100,
            "batch_size": 4 if smoke else 256,
            "encoder_batch_size": 4 if smoke else 16,
            "warmup_epochs": 1 if smoke else 10,
            "min_lr": 1e-5,
            "optimizer": {"target": "torch.optim.AdamW", "params": {"lr": 0.005}},
            "trainer": {
                "monitor": "roc_auc_macro",
                "monitor_criterion": "max",
                "load_best_model_at_last": True,
                "weight_decay": 0.05,
            },
        }
    )


def bind_data(task: dict, root: Path, output: Path) -> None:
    database = root / "ptbxl_database.csv"
    if (
        not task["protocol"]["smoke_test"]
        and hashlib.sha256(database.read_bytes()).hexdigest() != DATABASE_SHA256
    ):
        raise ValueError(
            "Expected the original PTB-XL 1.0.3 metadata. Use --smoke-test for a subset."
        )
    task["split"]["params"]["folds"] = read_folds(database)
    task["task"]["params"]["scp_statements_path"] = str(root / "scp_statements.csv")
    task["task"]["dataset"].update(
        metadata_cache_dir=str(output / "metadata"), num_workers=1
    )


class FrozenProbe(HeartLang):
    """Use the port's unchanged forward pass with cached frozen CLS features."""

    def embed(self, **kwargs):
        if "cached_cls" in kwargs:
            return kwargs["cached_cls"].to(self.device)
        return super().embed(**kwargs)


@torch.no_grad()
def _features(model, dataset, batch_size):
    model.eval()
    features = []
    for batch in get_dataloader(dataset, batch_size):
        vectors = model.embed(**batch).cpu()
        features.extend(
            {"cached_cls": x, "labels": y}
            for x, y in zip(vectors, batch["labels"], strict=True)
        )
    return features


def schedule(step: int, total: int, warmup: int, peak: float, minimum: float) -> float:
    """Linear warmup from zero followed by per-update cosine decay."""
    if step < warmup:
        return peak * step / max(1, warmup - 1)
    progress = (step - warmup) / (total - warmup)
    return minimum + 0.5 * (peak - minimum) * (1 + math.cos(math.pi * progress))


def fit(trainer, train, validation, seed, settings):
    """Score validation with all five labels and restore the best weights via Trainer."""
    vocab = train.output_processors["labels"].label_vocab
    if vocab != {name: i for i, name in enumerate(LABELS)}:
        raise ValueError("Training folds must contain all five PTB-XL superclasses")
    batch_size = settings["batch_size"]
    if isinstance(trainer.model, FrozenProbe):
        cached = [
            _features(trainer.model, part, settings["encoder_batch_size"])
            for part in (train, validation)
        ]
        train_loader = torch.utils.data.DataLoader(
            cached[0],
            batch_size,
            shuffle=True,
            generator=torch.Generator().manual_seed(seed),
            drop_last=len(train) >= batch_size,
        )
        val_loader = torch.utils.data.DataLoader(cached[1], batch_size)
    else:
        train_loader = get_dataloader(
            train,
            batch_size,
            shuffle=True,
            seed=seed,
            drop_last=len(train) >= batch_size,
        )
        val_loader = get_dataloader(validation, batch_size)

    def optimizer(params, lr):
        opt = torch.optim.AdamW(params, lr=lr)
        step = 0

        def update(optimizer, args, kwargs):
            nonlocal step
            rate = schedule(
                step,
                len(train_loader) * settings["epochs"],
                len(train_loader) * settings["warmup_epochs"],
                lr,
                settings["min_lr"],
            )
            for group in optimizer.param_groups:
                group["lr"] = rate
            step += 1

        opt.register_step_pre_hook(update)
        return opt

    trainer.train(
        train_loader,
        val_loader,
        epochs=settings["epochs"],
        optimizer_class=optimizer,
        optimizer_params=settings["optimizer"]["params"],
        **settings["trainer"],
    )
