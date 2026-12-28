from collections import defaultdict
from math import ceil
from pathlib import Path

import numpy as np
import torch
from torch.utils.data import DataLoader, Dataset, Sampler, get_worker_info

from augmentation import CONFIG, group_noise, prepare_audio
from dataset import index_datasets
from features import LogMelSpectrogram, MEL_CONFIG

import wave
from tqdm import tqdm

import logging
logger = logging.getLogger(__name__)


BATCH_COUNTS = {
    "positive": 48,
    "hard_negative": 32,
    "speech_negative": 48,
    "noise": 8,
    "sound_events": 8,
}


def speaker_key(path):
    model = path.parent.parent.name
    speaker = path.parent.name

    family, _, quality = model.rpartition("-")
    if quality not in ("x_low", "low", "medium", "high"):
        family = model
    return family, speaker


def filter_long_positives(paths, config):
    valid = []
    max_duration = config["window_seconds"]

    for path in tqdm(paths, desc="Checking positive durations"):
        with wave.open(str(path), "rb") as wav:
            duration = wav.getnframes() / wav.getframerate()

        if duration > max_duration:
            logger.warning(f"Skipping {path} ({duration:.3f}s > {max_duration}s)")
        else:
            valid.append(path)

    logger.info(f"Excluded {len(paths) - len(valid):,} long positive samples.")

    return valid


def split_datasets(datasets, validation_fraction=0.15, seed=67):
    if not 0 < validation_fraction < 1:
        raise ValueError("validation_fraction must be between 0 and 1.")

    rng = np.random.default_rng(seed)
    train, val = {}, {}

    def validation_keys(keys):
        if len(keys) < 2:
            return set()

        count = max(1, min(len(keys) - 1, round(len(keys) * validation_fraction)))
        return {keys[i] for i in rng.permutation(len(keys))[:count]}

    generated = ("positive", "hard_negative")
    speakers = sorted({
        speaker_key(path)
        for name in generated
        for path in datasets[name]
    })
    val_speakers = validation_keys(speakers)

    for name, paths in datasets.items():
        if name in generated:
            selected = {path for path in paths if speaker_key(path) in val_speakers}
        elif name in ("noise", "sound_events"):
            selected = set().union(*(validation_keys(group) for group in group_noise(paths).values()))
        else:
            selected = validation_keys(paths)

        train[name] = [path for path in paths if path not in selected]
        val[name] = [path for path in paths if path in selected]

        if not train[name] or not val[name]:
            raise ValueError(f"Cannot create non-empty train/validation splits for {name}.")

    return train, val


class WakeWordDataset(Dataset):
    def __init__(self, datasets, training=True, seed=67, config=CONFIG):
        self.datasets = datasets
        self.training = training
        self.seed = seed
        self.config = dict(config)
        self.noise_groups = group_noise(
            datasets["noise"] + datasets["sound_events"]
        )
        self.transform = LogMelSpectrogram({
            **MEL_CONFIG, "sample_rate": self.config["sample_rate"]
        })

        self.samples = [
            (name, path)
            for name in (*BATCH_COUNTS, "mined_negative")
            for path in datasets.get(name, [])
        ]

        self.rng = None
        self.rng_seed = None

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, index):
        category, path = self.samples[index]

        if self.training:
            worker = get_worker_info()
            seed = worker.seed if worker else self.seed

            if self.rng_seed != seed:
                self.rng = np.random.default_rng(seed)
                self.rng_seed = seed

            rng = self.rng
        else:
            rng = np.random.default_rng(self.seed + index)

        try:
            audio = prepare_audio(
                path, category, self.datasets,
                self.noise_groups, rng, self.config
            )

            features = self.transform(torch.from_numpy(audio))
        except Exception as exc:
            raise RuntimeError(
                f"Failed to process {category} sample: {path}: {exc}"
            ) from exc

        label = torch.tensor(float(category == "positive"), dtype=torch.float32)
        return features, label


class BalancedBatchSampler(Sampler):
    def __init__(self, dataset, counts=BATCH_COUNTS, steps_per_epoch=None, seed=67):
        self.counts = dict(counts)
        self.seed = seed

        self.indices = defaultdict(list)
        for index, (category, _) in enumerate(dataset.samples):
            self.indices[category].append(index)

        if set(self.counts) != set(self.indices) or any(
            count <= 0 for count in self.counts.values()
        ):
            raise ValueError("Provide positive counts for every available sample category.")

        self.steps = steps_per_epoch if steps_per_epoch is not None else max(
            ceil(len(self.indices[name]) / count)
            for name, count in self.counts.items()
        )

        if self.steps <= 0:
            raise ValueError("steps_per_epoch must be positive.")

        self.set_epoch(1)

    def set_epoch(self, epoch, start_batch=0):
        if not 0 <= start_batch <= self.steps:
            raise ValueError("Invalid batch position.")
        self.epoch = epoch
        self.start_batch = start_batch

    def __len__(self):
        return self.steps - self.start_batch

    def _shuffled_indices(self, name, rng):
        while True:
            yield from rng.permutation(self.indices[name])

    def __iter__(self):
        rng = np.random.default_rng([self.seed, self.epoch])
        queues = {name: self._shuffled_indices(name, rng) for name in self.counts}

        for batch_index in range(self.steps):
            batch = [
                int(next(queues[name]))
                for name, count in self.counts.items()
                for _ in range(count)
            ]
            rng.shuffle(batch)

            if batch_index >= self.start_batch:
                yield batch


def make_dataloaders(
    root="data/datasets",
    validation_fraction=0.15,
    batch_counts=BATCH_COUNTS,
    steps_per_epoch=None,
    num_workers=2,
    seed=67,
    config=CONFIG,
    pin_memory=False,
    worker_init_fn=None,
    mined_negative_dir=None,
):
    datasets = index_datasets(root)
    datasets["positive"] = filter_long_positives(
        datasets["positive"], config
    )

    train_files, val_files = split_datasets(
        datasets, validation_fraction, seed
    )

    if mined_negative_dir is not None:
        paths = sorted((Path(root) / mined_negative_dir).rglob("*.wav"))

        if not paths:
            raise ValueError(f"No mined samples found in {mined_negative_dir}")

        train_files["mined_negative"] = paths

    train = WakeWordDataset(train_files, training=True, seed=seed, config=config)
    val = WakeWordDataset(val_files, training=False, seed=seed, config=config)

    sampler = BalancedBatchSampler(train, batch_counts, steps_per_epoch, seed)

    options = {
        "num_workers": num_workers,
        "persistent_workers": num_workers > 0,
        "pin_memory": pin_memory,
        "worker_init_fn": worker_init_fn,
    }
    train_loader = DataLoader(
        train, batch_sampler=sampler,
        generator=torch.Generator().manual_seed(seed), **options,
    )
    val_loader = DataLoader(
        val, batch_size=sum(batch_counts.values()), shuffle=False,
        generator=torch.Generator().manual_seed(seed + 1), **options,
    )

    return train_loader, val_loader


if __name__ == "__main__":
    train_loader, val_loader = make_dataloaders(num_workers=0, steps_per_epoch=1)
    print(f"Training samples: {len(train_loader.dataset):,}")
    print(f"Validation samples: {len(val_loader.dataset):,}")

    x, y = next(iter(train_loader))
    print("Features:", x.shape, "Labels:", y.shape)
    print("Positive samples:", int(y.sum().item()))
