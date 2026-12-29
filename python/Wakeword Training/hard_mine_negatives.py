import csv
import json
import logging
from pathlib import Path

import numpy as np
import torch
from scipy.io import wavfile
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

from augmentation import group_noise, peak_limit, prepare_audio, rms
from dataset import index_datasets
from features import LogMelSpectrogram
from model import WakeWordModel
from training_data import filter_long_positives, split_datasets

logger = logging.getLogger(__name__)

CONFIG = {
    "model_dir": "data/models/test5",
    "output_dir": "data/datasets/mined_negatives/test5",
    "categories": ["hard_negative", "speech_negative", "noise", "sound_events"],
    "threshold": None,
    "candidates_per_file": 4,  # One clean window, three normally augmented.
    "files_per_batch": 16,
    "max_per_category": 500,  # Maximum original mined windows per category.
    "variants_per_sample": 2,
    "variant_min_score": 0.30,
    "gain_db": (-2.0, 2.0),
    "shift_seconds": 0.04,
    "noise_snr_db": (35.0, 45.0),
    "seed": 67*3,
    "device": "cpu",
    "torch_threads": 8,
}


def lightly_augment(audio, sample_rate, rng, config):
    audio = audio * 10 ** (rng.uniform(*config["gain_db"]) / 20)

    max_shift = min(len(audio) - 1, round(config["shift_seconds"] * sample_rate))
    shift = int(rng.integers(-max_shift, max_shift + 1))

    if shift > 0:
        audio = np.pad(audio[:-shift], (shift, 0))
    elif shift < 0:
        audio = np.pad(audio[-shift:], (0, -shift))

    noise = rng.normal(0, 1, len(audio)).astype(np.float32)
    snr = rng.uniform(*config["noise_snr_db"])
    audio = audio + noise * (rms(audio) / max(rms(noise), 1e-8)) * 10 ** (-snr / 20)
    return peak_limit(audio)


@torch.inference_mode()
def score_windows(windows, model, transform, device):
    audio = torch.from_numpy(np.stack(windows)).to(device)
    return torch.sigmoid(model(transform(audio))).reshape(-1).cpu().numpy()


def save_sample(path, audio, sample_rate):
    pcm = np.clip(np.rint(audio * 32768), -32768, 32767).astype(np.int16)
    wavfile.write(path, sample_rate, pcm)


def mine_category(category, datasets, noise_groups, model, transform,
                  device, augmentation, threshold, output, writer, rng, config):
    paths = datasets[category]
    paths = [paths[i] for i in rng.permutation(len(paths))]
    directory = output / category
    directory.mkdir()
    sample_rate = augmentation["sample_rate"]
    clean = {**augmentation, "clean_probability": 1.0}
    count = saved = 0

    with tqdm(total=len(paths), desc=category, unit="file") as progress:
        for start in range(0, len(paths), config["files_per_batch"]):
            batch = paths[start:start + config["files_per_batch"]]
            windows, sources = [], []

            for path in batch:
                try:
                    candidates = [
                        prepare_audio(
                            path, category, datasets, noise_groups, rng,
                            clean if i == 0 else augmentation,
                        )
                        for i in range(config["candidates_per_file"])
                    ]
                except (OSError, ValueError, EOFError) as exc:
                    logger.warning("Skipping %s: %s", path, exc)
                    continue

                windows.extend(candidates)
                sources.append(path)

            if windows:
                scores = score_windows(windows, model, transform, device)
                trials = config["candidates_per_file"]

                for i, source in enumerate(sources):
                    best = i * trials + int(np.argmax(scores[i * trials:(i + 1) * trials]))
                    score = float(scores[best])
                    if not np.isfinite(score) or score < threshold:
                        continue

                    audio = windows[best]
                    count += 1
                    variants = [
                        lightly_augment(audio, sample_rate, rng, config)
                        for _ in range(config["variants_per_sample"])
                    ]
                    variant_scores = (
                        score_windows(variants, model, transform, device)
                        if variants else []
                    )

                    samples = [(audio, score)] + list(zip(variants, variant_scores))
                    for j, (sample, sample_score) in enumerate(samples):
                        if j and (
                            not np.isfinite(sample_score)
                            or sample_score < config["variant_min_score"]
                        ):
                            continue

                        path = directory / f"{count:05d}_{j:02d}_score-{sample_score:.6f}.wav"
                        save_sample(path, sample, sample_rate)
                        writer.writerow([
                            category, str(source), str(path.relative_to(output)),
                            "original_window" if j == 0 else "light_variant",
                            f"{float(sample_score):.8f}", best % trials,
                        ])
                        saved += 1

                    if count >= config["max_per_category"]:
                        break

            progress.update(len(batch))
            progress.set_postfix(mined=count, saved=saved)

            if count >= config["max_per_category"]:
                break

    return count, saved


def mine_hard_negatives(config=CONFIG):
    if any(config[key] <= 0 for key in (
        "candidates_per_file", "files_per_batch", "max_per_category", "torch_threads"
    )) or config["variants_per_sample"] < 0 or config["shift_seconds"] < 0:
        raise ValueError("Invalid mining counts or shift range.")

    allowed = {"hard_negative", "speech_negative", "noise", "sound_events"}
    if not config["categories"] or not set(config["categories"]) <= allowed:
        raise ValueError("Mine only known negative categories.")

    model_dir = Path(config["model_dir"])
    metadata = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
    training = metadata["training"]
    augmentation = metadata["augmentation"]
    mel = dict(metadata["features"])
    eps = mel.pop("log_epsilon")
    if mel["sample_rate"] != augmentation["sample_rate"]:
        raise ValueError("Feature and augmentation sample rates differ.")

    threshold = config["threshold"]
    if threshold is None:
        threshold = training["threshold"]
    if not 0 <= config["variant_min_score"] <= threshold <= 1:
        raise ValueError("Expected 0 <= variant_min_score <= threshold <= 1.")

    torch.set_num_threads(config["torch_threads"])
    device = torch.device(config["device"])
    model = WakeWordModel().to(device)
    model.load_state_dict(
        torch.load(model_dir / "best.pt", map_location="cpu", weights_only=True)
    )
    model.eval()
    transform = LogMelSpectrogram(mel, eps=eps).to(device).eval()

    datasets = index_datasets(training["root"])
    datasets["positive"] = filter_long_positives(datasets["positive"], augmentation)
    datasets, validation = split_datasets(
        datasets, training["validation_fraction"], training["seed"]
    )
    # Detect common changes to the original dataset inventory.
    for name, split in (("train_files", datasets), ("validation_files", validation)):
        expected = metadata.get(name)
        if expected is not None:
            expected = dict(expected)
            if name == "train_files":
                expected.pop("mined_negative", None)

            actual = {k: len(v) for k, v in split.items()}
            if expected != actual:
                raise ValueError(
                    f"{name} differs from the original model. "
                    "Check your datasets."
                )

    noise_groups = group_noise(datasets["noise"] + datasets["sound_events"])
    rng = np.random.default_rng(config["seed"])
    output = Path(config["output_dir"])
    output.mkdir(parents=True, exist_ok=False)
    (output / "config.json").write_text(
        json.dumps({**config, "threshold": threshold, "training": training,
                    "augmentation": augmentation, "features": metadata["features"]},
                   indent=2), encoding="utf-8",
    )

    logger.info("Mining with %s at threshold %.3f", model_dir, threshold)

    with (output / "manifest.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["category", "source", "file", "kind", "score", "candidate"])

        for category in config["categories"]:
            count, saved = mine_category(
                category, datasets, noise_groups, model, transform, device,
                augmentation, threshold, output, writer, rng, config,
            )
            file.flush()
            logger.info("%s: %d originals, %d files saved", category, count, saved)

    logger.info("Mining complete: %s", output)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    with logging_redirect_tqdm():
        mine_hard_negatives()
