import sys
import csv
import json
import logging
from datetime import datetime
from math import gcd
from pathlib import Path
from time import monotonic

import numpy as np
import sounddevice as sd
import torch
from scipy.io import wavfile
from scipy.signal import resample_poly
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

from features import LogMelSpectrogram
from model import WakeWordModel


logger = logging.getLogger(__name__)

CONFIG = {
    "model_dir": None,
    "microphone": None,
    "capture_rate": None,
    "hop_seconds": 0.1,
    "positive_threshold": 0.33,
    "consecutive_positives": 3,
    "near_threshold": 0.28,
    "event_gap_seconds": 0.40,
    "max_event_seconds": 5.0,
    "torch_threads": 1,
}


def prepare_window(audio, capture_rate, sample_rate, size):
    if capture_rate != sample_rate:
        divisor = gcd(capture_rate, sample_rate)
        audio = resample_poly(audio, sample_rate // divisor, capture_rate // divisor)

    audio = audio[:size]
    if len(audio) < size:
        audio = np.pad(audio, (0, size - len(audio)))

    return (audio / max(1.0, np.max(np.abs(audio)))).astype(np.float32)


class EventRecorder:
    def __init__(self, directory, sample_rate, positive, near, gap, max_duration, consecutive_positives):
        if consecutive_positives < 1:
            raise ValueError("consecutive_positives must be at least 1.")

        self.directory = directory
        self.sample_rate = sample_rate
        self.positive = positive
        self.near = near
        self.gap = gap
        self.max_duration = max_duration
        self.peak = None
        self.count = 0

        self.required = consecutive_positives
        self.consecutive = 0
        self.confirmed = False

        for category in ("positive", "near_positive"):
            (directory / category).mkdir(parents=True, exist_ok=True)

    def update(self, audio, score, elapsed):
        if self.peak is not None and (
            elapsed - self.last_above >= self.gap
            or elapsed - self.start >= self.max_duration
        ):
            self.flush()

        if score >= self.positive:
            self.consecutive += 1
        else:
            self.consecutive = 0

        if self.consecutive >= self.required:
            self.confirmed = True

        if score < self.near:
            return

        self.last_above = elapsed

        if self.peak is None:
            self.start = elapsed
            self.peak = (score, elapsed, audio.copy())
        elif score > self.peak[0]:
            self.peak = (score, elapsed, audio.copy())

    def flush(self):
        if self.peak is None:
            return

        score, elapsed, audio = self.peak
        category = "positive" if self.confirmed else "near_positive"
        self.count += 1
        path = self.directory / category / (
            f"{self.count:05d}_{elapsed:09.2f}s_score-{score:.6f}.wav"
        )

        pcm = np.clip(np.rint(audio * 32768), -32768, 32767).astype(np.int16)
        wavfile.write(path, self.sample_rate, pcm)
        logger.info("Saved %s (score %.4f): %s", category, score, path.name)
        self.peak = None
        self.consecutive = 0
        self.confirmed = False


def live_validate(config=CONFIG):
    model_dir = config.get("model_dir") or (sys.argv[1] if len(sys.argv) > 1 else None)
    if not model_dir:
        raise ValueError("Model directory not provided. Set 'model_dir' in the config or pass it as first arg.")
    model_dir = Path(model_dir)
    metadata = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))

    mel_config = dict(metadata["features"])
    eps = mel_config.pop("log_epsilon")
    sample_rate = mel_config["sample_rate"]
    window_seconds = metadata["augmentation"]["window_seconds"]
    size = round(sample_rate * window_seconds)

    positive = config["positive_threshold"]
    if positive is None:
        positive = metadata["training"]["threshold"]
    near = config["near_threshold"]

    if not 0 <= near < positive <= 1:
        raise ValueError("Thresholds must satisfy 0 <= near < positive <= 1.")

    torch.set_num_threads(config["torch_threads"])
    model = WakeWordModel()
    model.load_state_dict(
        torch.load(model_dir / "best.pt", map_location="cpu", weights_only=True)
    )
    model.eval()
    transform = LogMelSpectrogram(mel_config, eps=eps).eval()

    microphone = sd.query_devices(config["microphone"], "input")
    capture_rate = int(config["capture_rate"] or microphone["default_samplerate"])
    window_size = round(window_seconds * capture_rate)
    hop = round(config["hop_seconds"] * capture_rate)

    if not 0 < hop <= window_size:
        raise ValueError("Hop must be greater than zero and at most one window.")

    output = (
        model_dir / "live_validation" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    )
    recorder = EventRecorder(
        output, sample_rate, positive, near,
        config["event_gap_seconds"],
        config["max_event_seconds"],
        config["consecutive_positives"],
    )

    (output / "config.json").write_text(json.dumps({
        **config,
        "positive_threshold": positive,
        "capture_rate": capture_rate,
        "sample_rate": sample_rate,
        "window_seconds": window_seconds,
        "features": metadata["features"],
        "microphone_name": microphone["name"],
    }, indent=2), encoding="utf-8")

    buffer = np.zeros(window_size, dtype=np.float32)
    filled = 0

    logger.info("Microphone: %s (%d Hz)", microphone["name"], capture_rate)
    logger.info("Window: %.2fs | Hop: %.3fs", window_seconds, hop / capture_rate)
    logger.info("Positive >= %.3f | Near >= %.3f", positive, near)
    logger.info("Saving detections to %s", output)
    logger.info("Listening. Press Ctrl+C to stop.")

    try:
        with (
            sd.InputStream(
                device=config["microphone"],
                samplerate=capture_rate,
                channels=1,
                dtype="float32",
                blocksize=hop,
            ) as stream,
            (output / "scores.csv").open("w", newline="", encoding="utf-8") as file,
            torch.inference_mode(),
            tqdm(desc="Listening", unit="window") as progress,
        ):
            writer = csv.writer(file)
            writer.writerow(["elapsed_seconds", "score", "prediction"])
            started = monotonic()

            while True:
                chunk, overflowed = stream.read(hop)

                if overflowed:
                    logger.warning("Microphone overflow. Resetting audio window.")
                    recorder.flush()
                    filled = 0

                buffer[:-hop] = buffer[hop:]
                buffer[-hop:] = chunk[:, 0]
                filled = min(filled + hop, window_size)

                if filled < window_size:
                    continue

                audio = prepare_window(buffer, capture_rate, sample_rate, size)
                features = transform(torch.from_numpy(audio)).unsqueeze(0)
                # score = torch.sigmoid(model(features)).item()

                logit = model(features).item()
                score = torch.sigmoid(torch.tensor(logit)).item()

                peak = np.max(np.abs(audio))
                rms = np.sqrt(np.mean(audio ** 2))
                dbfs = 20 * np.log10(max(rms, 1e-10))

                elapsed = monotonic() - started

                recorder.update(audio, score, elapsed)

                category = (
                    "positive" if recorder.consecutive >= recorder.required
                    else "near_positive" if score >= near
                    else "negative"
                )

                writer.writerow([f"{elapsed:.3f}", f"{score:.8f}", category])
                file.flush()

                progress.set_postfix_str(
                    f"score={score:.3e} | "
                    f"logit={logit:.2f} | "
                    f"peak={peak:.4f} | "
                    f"rms={dbfs:.1f} dBFS | "
                    f"consecutive={recorder.consecutive}/{recorder.required} | "
                    f"{category} | saved={recorder.count}",
                    refresh=False,
                )
                progress.update(1)

    except KeyboardInterrupt:
        logger.info("Stopping live validation.")
    finally:
        recorder.flush()
        logger.info("Saved %d clips to %s", recorder.count, output)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    with logging_redirect_tqdm():
        live_validate(CONFIG)
