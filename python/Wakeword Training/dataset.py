from math import gcd
from pathlib import Path

import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly


SAMPLE_RATE = 16_000

DATASETS = {
    "positive": "generated-piper-tts-samples/positive",
    "hard_negative": "generated-piper-tts-samples/negative",
    "speech_negative": "not-wake-words-speech-en",
    "noise": "ambient_noises",
    "sound_events": "ESC-50",
    "rir": "MIT_environmental_impulse_responses",
}


def index_datasets(root="data/datasets"):
    datasets = {}

    for name, folder in DATASETS.items():
        path = Path(root) / folder
        files = sorted(path.rglob("*.wav"))

        if not files:
            raise ValueError(f"No WAV files found in {path}")

        datasets[name] = files

    return datasets


def load_audio(path, sample_rate=SAMPLE_RATE):
    rate, audio = wavfile.read(path)

    if np.issubdtype(audio.dtype, np.integer):
        limits = np.iinfo(audio.dtype)
        audio = audio.astype(np.float32)

        if limits.min == 0:
            midpoint = (limits.max + 1) / 2
            audio = (audio - midpoint) / midpoint
        else:
            audio /= -limits.min
    else:
        audio = audio.astype(np.float32)

    if audio.ndim == 2:
        audio = audio.mean(axis=1)

    if rate != sample_rate:
        divisor = gcd(rate, sample_rate)
        audio = resample_poly(
            audio, sample_rate // divisor, rate // divisor
        )

    return audio.astype(np.float32, copy=False)


if __name__ == "__main__":
    datasets = index_datasets()

    for name, files in datasets.items():
        print(f"{name}: {len(files):,} files")
