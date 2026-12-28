import io
import json
import math
import random
import wave
import zlib
from pathlib import Path

import numpy as np
from openwakeword.data import generate_adversarial_texts
from piper_tts import PiperVoice, SynthesisConfig
from scipy.io import wavfile
from scipy.signal import resample_poly
from scipy.stats import qmc
from tqdm import tqdm

def load_negative_phrases():
    path = Path("data/datasets/negative_phrases.json")

    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))

    phrases = sorted(set(generate_adversarial_texts(
        input_text="jarvis clip that",
        N=500,
        include_partial_phrase=0.3,
        include_input_words=0.5,
    )))

    path.parent.mkdir(parents=True, exist_ok=True)

    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(phrases, indent=2), encoding="utf-8")
    temporary.replace(path)

    return phrases

CONFIG = {
    "models": sorted(str(path) for path in Path("data/datasets/piper-voices").rglob("*.onnx")),
    "output_dir": "data/datasets/generated-piper-tts-samples",
    "samples_per_phrase": {
        "positive": 5,
        "negative": 1,
    },
    "negative_phrases_per_speaker": 40,
    "sample_rate": 16_000,
    "seed": 67,
    "phrases": {
        "positive": [
            "Jarvis, clip that.",
            "Jarvis, clip that!",
            "Jarvis clip that",
            "Jarvis! Clip that!",
            "Jarvis... clip that.",
            "Jarvis, clip that?",
        ],
        "negative": load_negative_phrases(),
    },
    "parameter_ranges": {
        "length_scale": (0.75, 1.35),
        "noise_scale": (0.25, 0.75),
        "noise_w_scale": (0.25, 0.85),
        "volume": (0.65, 1.0),
        "sentence_silence": (0.02, 0.30),
    },
}


def sample_parameters(ranges, count, seed):
    sampler = qmc.LatinHypercube(d=len(ranges), seed=seed)
    lower, upper = np.array(list(ranges.values())).T
    values = qmc.scale(sampler.random(count), lower, upper)
    return [dict(zip(ranges, map(float, row))) for row in values]


def save_sample(voice, text, speaker_id, params, path, sample_rate):
    config = SynthesisConfig(speaker_id=speaker_id, **params)
    buffer = io.BytesIO()

    with wave.open(buffer, "wb") as wav:
        voice.synthesize_wav(text, wav, syn_config=config)

    buffer.seek(0)
    rate, audio = wavfile.read(buffer)

    if rate != sample_rate:
        divisor = math.gcd(rate, sample_rate)
        audio = resample_poly(
            audio.astype(np.float32),
            sample_rate // divisor,
            rate // divisor,
        )

    audio = np.clip(np.rint(audio), -32768, 32767).astype(np.int16)
    temporary = path.with_suffix(".tmp")
    wavfile.write(temporary, sample_rate, audio)
    temporary.replace(path)


def generate_samples(config):
    if not config["models"]:
        raise ValueError("No Piper models specified.")

    output_dir = Path(config["output_dir"])

    for model in tqdm(config["models"], desc="Models", position=0):
        model = Path(model)
        model_config = json.loads(model.with_suffix(".onnx.json").read_text(encoding="utf-8"))
        voice = PiperVoice.load(str(model))
        num_speakers = model_config["num_speakers"]

        for speaker_id in tqdm(
            range(num_speakers),
            desc=model.stem,
            position=1,
            leave=False,
        ):
            for label, phrases in config["phrases"].items():
                directory = output_dir / label / model.stem / str(speaker_id)
                directory.mkdir(parents=True, exist_ok=True)

                indexed_phrases = list(enumerate(phrases))

                if label == "negative":
                    key = f"{model.stem}/{speaker_id}/{label}"
                    rng = random.Random(config["seed"] ^ zlib.crc32(key.encode()))
                    count = min(config["negative_phrases_per_speaker"], len(indexed_phrases))
                    indexed_phrases = sorted(rng.sample(indexed_phrases, count))

                for phrase_id, phrase in indexed_phrases:
                    key = f"{model.stem}/{speaker_id}/{label}/{phrase}"
                    seed = config["seed"] ^ zlib.crc32(key.encode())
                    parameters = sample_parameters(
                        config["parameter_ranges"],
                        config["samples_per_phrase"][label],
                        seed,
                    )

                    for i, params in enumerate(parameters):
                        path = directory / f"{phrase_id:02d}_{i:04d}.wav"

                        if not path.exists():
                            save_sample(
                                voice,
                                phrase,
                                speaker_id,
                                params,
                                path,
                                config["sample_rate"],
                            )


if __name__ == "__main__":
    generate_samples(CONFIG)