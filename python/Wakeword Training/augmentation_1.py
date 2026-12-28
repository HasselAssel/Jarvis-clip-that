from collections import defaultdict

import numpy as np
from scipy.signal import fftconvolve

from dataset import load_audio


CONFIG = {
    "sample_rate": 16_000,
    "window_seconds": 2.5,
    "extend_probability": 0.6,
    "max_gap_seconds": 0.15,
    "rir_probability": 0.4,
    "noise_probability": 0.6,
    "snr_db": (5, 30),
}


def group_noise(paths):
    groups = defaultdict(list)

    for path in paths:
        groups[path.stem.split("_", 1)[0]].append(path)

    return dict(groups)


def random_noise_path(groups, rng):
    group = rng.choice(list(groups))
    return rng.choice(groups[group])


def fit_window(audio, size, rng, allow_crop=True):
    difference = size - len(audio)

    if difference < 0:
        if not allow_crop:
            raise ValueError("Positive phrase is longer than the input window.")

        start = rng.integers(-difference + 1)
        return audio[start:start + size]

    start = rng.integers(difference + 1)
    return np.pad(audio, (start, difference - start))


def extend_speech(audio, paths, size, sample_rate, max_gap, rng):
    while len(audio) < size:
        gap = rng.integers(int(sample_rate * max_gap) + 1)
        clip = load_audio(rng.choice(paths), sample_rate)

        if not len(clip):
            raise ValueError("Empty speech sample.")

        audio = np.concatenate((audio, np.zeros(gap, dtype=np.float32), clip))

    return audio


def apply_rir(audio, rir):
    energy = np.linalg.norm(rir)

    if energy < 1e-8:
        return audio

    delay = np.argmax(np.abs(rir))
    reverberated = fftconvolve(audio, rir / energy, mode="full")

    return reverberated[delay:delay + len(audio)]


def mix_noise(audio, noise, snr_db):
    signal_rms = np.sqrt(np.mean(audio ** 2))
    noise_rms = np.sqrt(np.mean(noise ** 2))

    if noise_rms > 1e-8:
        audio = audio + noise * (signal_rms / noise_rms) * 10 ** (-snr_db / 20)

    return audio


def prepare_audio(path, category, datasets, noise_groups, rng, config=CONFIG):
    if category not in ("positive", "hard_negative", "speech_negative", "noise"):
        raise ValueError(f"Not a training sample category: {category}")

    sample_rate = config["sample_rate"]
    size = round(sample_rate * config["window_seconds"])
    audio = load_audio(path, sample_rate)

    if not len(audio):
        raise ValueError(f"Empty audio file: {path}")

    if category == "speech_negative" and rng.random() < config["extend_probability"]:
        audio = extend_speech(
            audio, datasets["speech_negative"], size, sample_rate,
            config["max_gap_seconds"], rng,
        )

    audio = fit_window(audio, size, rng, allow_crop=category != "positive")

    if category != "noise" and rng.random() < config["rir_probability"]:
        rir = load_audio(rng.choice(datasets["rir"]), sample_rate)
        audio = apply_rir(audio, rir)

    if category != "noise" and rng.random() < config["noise_probability"]:
        noise = load_audio(random_noise_path(noise_groups, rng), sample_rate)
        noise = fit_window(noise, size, rng)
        audio = mix_noise(audio, noise, rng.uniform(*config["snr_db"]))

    peak = np.max(np.abs(audio))
    return (audio / max(1.0, peak)).astype(np.float32, copy=False)
