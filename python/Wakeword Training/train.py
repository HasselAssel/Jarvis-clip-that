import csv
import hashlib
import json
import signal
from math import ceil
from pathlib import Path
import matplotlib

import numpy as np
import torch
from torch import nn
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

from features import MEL_CONFIG
from model import WakeWordModel
from training_data import BATCH_COUNTS, make_dataloaders

import logging
logger = logging.getLogger(__name__)


CONFIG = {
    "root": "data/datasets",
    "models_dir": "data/models",
    "model_name": "test6",
    "initial_model": "data/models/test5/best.pt",
    "epochs": 5,
    "learning_rate": 1e-4,
    "weight_decay": 1e-4,
    "batch_counts": BATCH_COUNTS,
    "mined_negatives": {
        "enabled": True,
        "directory": "mined_negatives/test5",
        "batch_counts": {
            "speech_negative": 32,
            "mined_negative": 16,
        },
    },
    "steps_per_epoch": None,
    "validation_fraction": 0.15,
    "num_workers": 4,
    "seed": 67*67,
    "device": None,
    "threshold": 0.5,
    "target_fpr": 0.001,
    "resume": True,
    "checkpoint_every_batches": 100,
}


def atomic_save(obj, path):
    temporary = path.with_suffix(path.suffix + ".tmp")
    torch.save(obj, temporary)
    temporary.replace(path)


def write_metadata(directory, config, model, train_loader, val_loader, device, optimizer):
    metadata = {
        "training": config,
        "augmentation": train_loader.dataset.config,
        "features": {
            **MEL_CONFIG,
            "sample_rate": train_loader.dataset.config["sample_rate"],
            "log_epsilon": train_loader.dataset.transform.eps,
        },
        "model_class": type(model).__name__,
        "trainable_parameters": sum(p.numel() for p in model.parameters() if p.requires_grad),
        "device": str(device),
        "effective_learning_rate": optimizer.param_groups[0]["lr"],
        "train_files": {name: len(paths) for name, paths in train_loader.dataset.datasets.items()},
        "validation_files": {name: len(paths) for name, paths in val_loader.dataset.datasets.items()},
        "batches_per_epoch": train_loader.batch_sampler.steps,
        "batch_size": sum(config["batch_counts"].values()),
    }
    temporary = directory / "config.json.tmp"
    temporary.write_text(json.dumps(metadata, indent=2, default=str) + "\n", encoding="utf-8")
    temporary.replace(directory / "config.json")


def write_history(directory, history):
    if not history:
        return

    temporary = directory / "metrics.csv.tmp"
    with temporary.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(history[0]))
        writer.writeheader()
        writer.writerows(history)
    temporary.replace(directory / "metrics.csv")

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator, PercentFormatter

    epochs = [row["epoch"] for row in history]
    fig, axes = plt.subplots(3, 1, figsize=(9, 8), sharex=True, layout="constrained")

    axes[0].plot(epochs, [row["train_loss"] for row in history], "o-", label="Training")
    axes[0].plot(epochs, [row["validation_loss"] for row in history], "o-", label="Validation")
    axes[0].set_ylabel("BCE loss")
    axes[0].legend()

    axes[1].plot(epochs, [row["recall"] for row in history], "o-", color="tab:green")
    axes[1].set_ylabel("Recall")
    axes[1].yaxis.set_major_formatter(PercentFormatter(1.0))

    axes[2].plot(epochs, [row["false_positive_rate"] for row in history], "o-", color="tab:red")
    axes[2].set_ylabel("False positive rate")
    axes[2].yaxis.set_major_formatter(PercentFormatter(1.0))
    axes[2].set_ylim(bottom=0)
    axes[2].set_xlabel("Epoch")
    axes[2].xaxis.set_major_locator(MaxNLocator(integer=True))

    for ax in axes:
        ax.grid(alpha=0.25)

    temporary = directory / "training.png.tmp"
    fig.savefig(temporary, format="png", dpi=150)
    plt.close(fig)
    temporary.replace(directory / "training.png")


def describe_batches(loader, val_loader, counts):
    logger.info(f"Training files: {len(loader.dataset):,}")
    logger.info(f"Validation files: {len(val_loader.dataset):,}")
    logger.info("Training categories:")

    for name, count in counts.items():
        files = len(loader.dataset.datasets[name])
        logger.info(
            f"  {name}: {files:,} files, {count} per batch, "
            f"{ceil(files / count):,} batches to cover"
        )

    logger.info(f"Batch size: {sum(counts.values())}")
    logger.info(f"Batches per epoch: {loader.batch_sampler.steps:,}")
    logger.info(f"Sample presentations per epoch: {loader.batch_sampler.steps * sum(counts.values()):,}")


def ignore_sigint(_worker_id):
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def dataset_signature(loader):
    digest = hashlib.sha256()
    for category, paths in sorted(loader.dataset.datasets.items()):
        digest.update(category.encode() + b"\0")
        for path in paths:
            digest.update(str(path).encode() + b"\0")
    return digest.hexdigest()


def train_epoch(model, loader, criterion, optimizer, device, state,
                should_stop, save_progress, checkpoint_every):
    model.train()
    progress = tqdm(
        loader,
        desc="Training",
        total=loader.batch_sampler.steps,
        initial=state["batch"],
        leave=False,
    )

    for features, labels in progress:
        if should_stop():
            break

        features = features.to(device, non_blocking=True)
        labels = labels.to(device, non_blocking=True)

        optimizer.zero_grad(set_to_none=True)
        logits = model(features)
        loss = criterion(logits, labels)
        loss.backward()
        optimizer.step()

        state["loss_sum"] += loss.item() * labels.numel()
        state["samples"] += labels.numel()
        state["batch"] += 1

        progress.set_postfix(loss=f"{state['loss_sum'] / state['samples']:.4f}")

        if checkpoint_every and state["batch"] % checkpoint_every == 0:
            save_progress()

        if should_stop():
            break


def find_optimal_threshold(labels, scores, target_fpr):
    if not 0 <= target_fpr <= 1:
        raise ValueError("target_fpr must be between 0 and 1.")

    labels = np.asarray(labels, dtype=bool)
    scores = np.asarray(scores, dtype=np.float64)

    if labels.shape != scores.shape or labels.ndim != 1:
        raise ValueError("Expected one score per validation label.")
    if not np.isfinite(scores).all():
        raise ValueError("Validation scores contain non-finite values.")

    positives = int(labels.sum())
    negatives = len(labels) - positives
    if not positives or not negatives:
        raise ValueError("Threshold optimization requires both classes.")

    order = np.argsort(scores)[::-1]
    scores, labels = scores[order], labels[order]

    # Evaluate each distinct score, including all samples tied at that score.
    ends = np.flatnonzero(np.r_[scores[:-1] != scores[1:], True])
    tp = np.cumsum(labels, dtype=np.int64)[ends]
    fp = ends + 1 - tp
    recall = tp / positives
    fpr = fp / negatives
    valid = np.flatnonzero(fpr <= target_fpr)

    result = {
        "target_fpr": float(target_fpr),
        "threshold": None,
        "recall": 0.0,
        "false_positive_rate": 0.0,
        "validation_positives": positives,
        "validation_negatives": negatives,
    }

    if len(valid):
        best = valid[np.argmax(recall[valid])]
        if tp[best] > 0:
            result.update(
                threshold=float(scores[ends[best]]),
                recall=float(recall[best]),
                false_positive_rate=float(fpr[best]),
            )

    return result


def write_thresholds(directory, operating_point, epoch):
    path = directory / "thresholds.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps({"epoch": epoch, **operating_point}, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)
    logger.info("Saved optimal threshold to %s", path)


@torch.inference_mode()
def validate(model, loader, criterion, device, threshold, should_stop,
             target_fpr=0.001):
    model.eval()
    total_loss, total_samples = 0.0, 0
    tp, fp, positives, negatives = 0, 0, 0, 0
    all_scores, all_labels = [], []

    for features, labels in tqdm(loader, desc="Validation", leave=False):
        if should_stop():
            return None

        features = features.to(device, non_blocking=True)
        labels = labels.to(device, non_blocking=True)

        logits = model(features)
        loss = criterion(logits, labels)

        total_loss += loss.item() * labels.numel()
        total_samples += labels.numel()

        scores = logits.sigmoid()
        predicted = scores >= threshold
        actual = labels.bool()

        all_scores.extend(scores.cpu().reshape(-1).tolist())
        all_labels.extend(actual.cpu().reshape(-1).tolist())

        tp += (predicted & actual).sum().item()
        fp += (predicted & ~actual).sum().item()
        positives += actual.sum().item()
        negatives += (~actual).sum().item()

    if not positives or not negatives:
        raise ValueError("Validation requires both positive and negative samples.")

    recall = tp / positives
    false_positive_rate = fp / negatives
    optimal = find_optimal_threshold(all_labels, all_scores, target_fpr)

    if optimal["threshold"] is None:
        logger.warning(
            "No threshold achieves positive recall at target FPR %.3f%%.",
            100 * target_fpr,
        )
    else:
        logger.info(
            "Optimal threshold: %.8f | Recall: %.2f%% | FPR: %.3f%% "
            "(target <= %.3f%%)",
            optimal["threshold"], 100 * optimal["recall"],
            100 * optimal["false_positive_rate"], 100 * target_fpr,
        )

    return {
        "optimal_threshold": optimal,
        "loss": total_loss / total_samples,
        "accuracy": (tp + negatives - fp) / total_samples,
        "recall": recall,
        "false_positive_rate": false_positive_rate,
        "balanced_accuracy": (recall + 1 - false_positive_rate) / 2,
    }


def train(config=CONFIG):
    config = dict(config)
    if not 0 <= config["target_fpr"] <= 1:
        raise ValueError("target_fpr must be between 0 and 1.")
    mined = config["mined_negatives"]

    if mined["enabled"]:
        config["batch_counts"] = {
            **config["batch_counts"],
            **mined["batch_counts"],
        }

    torch.manual_seed(config["seed"])

    device = torch.device(
        config["device"] or ("cuda" if torch.cuda.is_available() else "cpu")
    )
    logger.info(f"Training on {device}")

    train_loader, val_loader = make_dataloaders(
        root=config["root"],
        validation_fraction=config["validation_fraction"],
        batch_counts=config["batch_counts"],
        steps_per_epoch=config["steps_per_epoch"],
        num_workers=config["num_workers"],
        seed=config["seed"],
        pin_memory=device.type == "cuda",
        worker_init_fn=ignore_sigint,
        mined_negative_dir=mined["directory"] if mined["enabled"] else None,
    )
    sampler = train_loader.batch_sampler

    describe_batches(train_loader, val_loader, config["batch_counts"])

    model = WakeWordModel().to(device)
    criterion = nn.BCEWithLogitsLoss()
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=config["learning_rate"],
        weight_decay=config["weight_decay"],
    )

    model_dir = Path(config["models_dir"]) / config["model_name"]
    output_path = model_dir / "best.pt"
    checkpoint_path = model_dir / "checkpoint.pt"

    if model_dir.exists() and any(model_dir.iterdir()):
        if not config["resume"] or not checkpoint_path.exists():
            raise FileExistsError(
                f"{model_dir} already contains files. Choose a new model_name "
                "to start a fresh training run."
            )

    model_dir.mkdir(parents=True, exist_ok=True)
    logger.info(f"Model directory: {model_dir}")

    schedule = {
        "seed": config["seed"],
        "batch_counts": list(config["batch_counts"].items()),
        "steps": sampler.steps,
        "training_files": dataset_signature(train_loader),
        "validation_files": dataset_signature(val_loader),
        "augmentation": train_loader.dataset.config,
    }

    state = {
        "epoch": 1,
        "batch": 0,
        "loss_sum": 0.0,
        "samples": 0,
        "best_val_loss": float("inf"),
        "history": [],
    }

    if config["resume"] and checkpoint_path.exists():
        checkpoint = torch.load(checkpoint_path, map_location="cpu", weights_only=True)

        if checkpoint["schedule"] != schedule:
            raise ValueError("Training data or sampling configuration changed. "
                             "Choose a new model_name to start a new run.")

        model.load_state_dict(checkpoint["model"])
        optimizer.load_state_dict(checkpoint["optimizer"])
        torch.set_rng_state(checkpoint["torch_rng"])

        if device.type == "cuda" and checkpoint["cuda_rng"] is not None:
            torch.cuda.set_rng_state(checkpoint["cuda_rng"], device)

        state = checkpoint["state"]
        state.setdefault("history", [])
        logger.info(
            f"Resuming epoch {state['epoch']}, "
            f"{state['batch']}/{sampler.steps} batches completed"
        )
    elif config.get("initial_model"):
        model.load_state_dict(
            torch.load(
                config["initial_model"],
                map_location="cpu",
                weights_only=True,
            )
        )
        logger.info("Fine-tuning from %s", config["initial_model"])

    def save_progress():
        atomic_save({
            "model": model.state_dict(),
            "optimizer": optimizer.state_dict(),
            "state": state,
            "schedule": schedule,
            "torch_rng": torch.get_rng_state(),
            "cuda_rng": torch.cuda.get_rng_state(device) if device.type == "cuda" else None,
        }, checkpoint_path)

    pause_requested = False

    def should_stop():
        return pause_requested

    def request_pause(_signum, _frame):
        nonlocal pause_requested
        if pause_requested:
            raise KeyboardInterrupt
        pause_requested = True

    previous_handler = signal.signal(signal.SIGINT, request_pause)

    try:
        if not checkpoint_path.exists():
            save_progress()
        write_metadata(model_dir, config, model, train_loader, val_loader, device, optimizer)
        write_history(model_dir, state["history"])

        if state["epoch"] > config["epochs"]:
            logger.info("Training already completed. Evaluating saved best model.")
            if not output_path.is_file():
                raise FileNotFoundError(f"No best model found at {output_path}")

            model.load_state_dict(
                torch.load(output_path, map_location="cpu", weights_only=True)
            )
            metrics = validate(
                model, val_loader, criterion, device, config["threshold"],
                should_stop, target_fpr=config["target_fpr"],
            )
            if metrics is not None:
                best_epoch = min(
                    state["history"], key=lambda row: row["validation_loss"]
                )["epoch"] if state["history"] else None
                write_thresholds(model_dir, metrics["optimal_threshold"], best_epoch)
            return

        while state["epoch"] <= config["epochs"] and not should_stop():
            sampler.set_epoch(state["epoch"], state["batch"])

            if len(sampler):
                train_epoch(
                    model, train_loader, criterion, optimizer, device, state,
                    should_stop, save_progress, config["checkpoint_every_batches"],
                )

            if should_stop():
                break

            metrics = validate(
                model, val_loader, criterion, device, config["threshold"],
                should_stop, target_fpr=config["target_fpr"],
            )
            if metrics is None:
                break

            train_loss = state["loss_sum"] / state["samples"]
            logger.info(
                f"Epoch {state['epoch']:02d}/{config['epochs']} | "
                f"Train loss: {train_loss:.4f} | "
                f"Val loss: {metrics['loss']:.4f} | "
                f"Recall: {metrics['recall']:.2%} | "
                f"FPR: {metrics['false_positive_rate']:.3%} | "
                f"Balanced accuracy: {metrics['balanced_accuracy']:.2%}"
            )

            if metrics["loss"] < state["best_val_loss"]:
                state["best_val_loss"] = metrics["loss"]
                atomic_save(model.state_dict(), output_path)
                write_thresholds(model_dir, metrics["optimal_threshold"], state["epoch"])
                logger.info(f"Saved best model to {output_path}")

            state["history"].append({
                "epoch": state["epoch"],
                "train_loss": train_loss,
                "validation_loss": metrics["loss"],
                "accuracy": metrics["accuracy"],
                "recall": metrics["recall"],
                "false_positive_rate": metrics["false_positive_rate"],
                "balanced_accuracy": metrics["balanced_accuracy"],
                "threshold": config["threshold"],
                "learning_rate": optimizer.param_groups[0]["lr"],
            })
            state.update(epoch=state["epoch"] + 1, batch=0, loss_sum=0.0, samples=0)
            save_progress()
            write_history(model_dir, state["history"])

        if should_stop():
            save_progress()
            logger.info(
                f"Paused at epoch {state['epoch']}, "
                f"{state['batch']}/{sampler.steps} batches completed."
            )
            logger.info(f"Checkpoint saved to {checkpoint_path}")
        else:
            logger.info("Training complete.")

    finally:
        signal.signal(signal.SIGINT, previous_handler)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    with logging_redirect_tqdm():
        train()
