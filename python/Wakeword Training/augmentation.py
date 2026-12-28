from collections import defaultdict
import re

import numpy as np
from scipy.signal import butter, fftconvolve, istft, lfilter, resample, sosfilt, stft

from dataset import load_audio


CONFIG = {
    "sample_rate": 16_000,
    "window_seconds": 2.5,

    # Keep a share of the original recordings.
    "clean_probability": 0.15,

    # Speaking rate (1.0 = unchanged) and pitch (semitones).
    "speed_probability": 0.50,
    "speed_range": (0.65, 1.50),
    "pitch_probability": 0.30,
    "pitch_semitones": (-3.0, 3.0),

    # Non-overlapping speech before and/or after the main utterance.
    "extend_probability": 0.50,
    "max_gap_seconds": 0.15,

    # Room acoustics and overlapping background audio.
    "rir_probability": 0.40,
    "noise_probability": 0.65,
    "snr_db": (0.0, 40.0),
    "background_speech_probability": 0.25,  # Conditional on mixing background.

    # Short sound events, independent of continuous background mixing.
    "impulse_probability": 0.35,
    "impulse_repeat_probability": 0.25,
    "impulse_duration_seconds": (0.08, 1.0),
    "impulse_snr_db": (-3.0, 25.0),

    # Simulate different microphones and recording levels.
    "filter_probability": 0.35,
    "highpass_hz": (30.0, 180.0),
    "lowpass_hz": (3000.0, 7600.0),
    "gain_probability": 0.80,
    "rms_dbfs": (-40.0, -12.0),

    # Microphone dynamics and occasional distortion.
    "compression_probability": 0.20,
    "compression_threshold_dbfs": (-32.0, -12.0),
    "compression_ratio": (1.5, 4.0),
    "clipping_probability": 0.05,
    "clipping_peak_fraction": (0.55, 0.98),
}

# ESC-50 target IDs encoded in the original WAV filenames.
# The remaining ESC-50 classes can still serve as ordinary background noise.
ESC50_EVENT_TARGETS = {21, 22, 24, 25, 26, 30, 31, 32, 34, 39}
IMPULSE_GROUP = "impulsive"


def sample_value(rng, bounds, mode):
    low, high = bounds
    if low == high:
        return float(low)
    return float(rng.triangular(low, np.clip(mode, low, high), high))


def noise_group(path):
    stem = path.stem.lower()
    folders = {part.lower().replace("-", "").replace("_", "") for part in path.parent.parts}

    if "impulsive" in folders or "impulsenoises" in folders or stem.startswith("impulse_"):
        return IMPULSE_GROUP

    if stem.startswith(("esc50_", "esc-50_")) or any(
        folder.startswith("esc50") for folder in folders
    ):
        # Also recognize native ESC-50 filenames, including prefixed copies.
        original = re.search(r"(?:^|_)[1-5]-\d+-[a-z]+-(\d{1,2})$", stem)
        if original and int(original.group(1)) not in ESC50_EVENT_TARGETS:
            return "esc50_ambient"
        # Renamed ESC-50 files are assumed to be the selected event classes.
        return IMPULSE_GROUP

    return stem.split("_", 1)[0]


def group_noise(paths):
    groups = defaultdict(list)

    for path in paths:
        groups[noise_group(path)].append(path)

    return dict(groups)


def random_noise_path(groups, rng, *, impulsive=False):
    eligible = [
        name for name, paths in groups.items()
        if paths and (name == IMPULSE_GROUP) == impulsive
    ]
    if not eligible:
        return None

    group = rng.choice(eligible)
    paths = groups[group]
    return paths[int(rng.integers(len(paths)))]


def fit_window(audio, size, rng, allow_crop=True):
    difference = size - len(audio)

    if difference < 0:
        if not allow_crop:
            raise ValueError("Positive phrase is longer than the input window.")

        start = rng.integers(-difference + 1)
        return audio[start:start + size]

    start = rng.integers(difference + 1)
    return np.pad(audio, (start, difference - start))


def background_window(audio, size, rng):
    if not len(audio):
        raise ValueError("Empty background audio.")

    if len(audio) < size:
        # Keep short ambient recordings continuous rather than padding noise
        # with artificial silence.
        audio = np.tile(audio, (size + len(audio) - 1) // len(audio) + 1)

    start = rng.integers(len(audio) - size + 1)
    return audio[start:start + size]


def impulse_window(audio, size, sample_rate, rng, config):
    """Extract an active sound event and position it randomly in the window."""
    if not len(audio):
        raise ValueError("Empty impulse audio.")

    # Find energetic 20 ms frames rather than blindly cropping the recording.
    frame_size = max(1, round(0.02 * sample_rate))
    frames = np.pad(audio, (0, (-len(audio)) % frame_size)).reshape(-1, frame_size)
    powers = np.mean(np.square(frames, dtype=np.float64), axis=1)
    window = np.zeros(size, dtype=np.float32)
    if powers.max() <= 1e-16:
        return window, 0.0
    candidates = np.flatnonzero(powers >= powers.max() * 0.25)
    frame = int(rng.choice(candidates))
    frame_start = frame * frame_size
    frame_end = min(len(audio), frame_start + frame_size)
    anchor = frame_start + int(np.argmax(np.abs(audio[frame_start:frame_end])))

    duration = sample_value(rng, config["impulse_duration_seconds"], 0.35)
    length = max(1, min(len(audio), size, round(duration * sample_rate)))
    # Keep the selected event within the excerpt, even at recording boundaries.
    before = int(rng.integers(length // 4, max(length // 4 + 1, 3 * length // 4)))
    start = int(np.clip(anchor - before, 0, len(audio) - length))
    clip = audio[start:start + length].copy()

    # Gentle fades avoid artificial clicks without fading out the chosen event.
    fade = min(round(0.005 * sample_rate), len(clip) // 2)
    if fade:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        if anchor - start >= fade:
            clip[:fade] *= ramp
        if start + length - 1 - anchor >= fade:
            clip[-fade:] *= ramp[::-1]

    offset = int(rng.integers(size - length + 1))
    window[offset:offset + length] = clip
    return window, active_rms(clip, sample_rate)


def mix_impulses(audio, noise_groups, signal_rms, sample_rate, rng, config):
    # Measure each event's active level, not the mostly silent padded window.
    count = 1 + int(rng.random() < config["impulse_repeat_probability"])
    for _ in range(count):
        path = random_noise_path(noise_groups, rng, impulsive=True)
        if path is None:
            break
        event, event_rms = impulse_window(
            load_audio(path, sample_rate), len(audio), sample_rate, rng, config
        )
        if event_rms > 1e-8:
            snr = sample_value(rng, config["impulse_snr_db"], 10.0)
            audio = audio + event * (signal_rms / event_rms) * 10 ** (-snr / 20)
    return audio


def speech_fragment(paths, size, sample_rate, rng, max_gap=0.15):
    if size <= 0:
        return np.empty(0, dtype=np.float32)

    remaining = size
    pieces = []

    while remaining > 0:
        clip = load_audio(paths[int(rng.integers(len(paths)))], sample_rate)
        if not len(clip):
            raise ValueError("Empty speech sample.")

        if len(clip) > remaining:
            start = rng.integers(len(clip) - remaining + 1)
            clip = clip[start:start + remaining]

        fade = min(round(0.005 * sample_rate), len(clip) // 2)
        if fade:
            clip = clip.copy()
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
            clip[:fade] *= ramp
            clip[-fade:] *= ramp[::-1]

        pieces.append(clip)
        remaining -= len(clip)

        if remaining > 0:
            gap = min(remaining, rng.integers(round(max_gap * sample_rate) + 1))
            pieces.append(np.zeros(gap, dtype=np.float32))
            remaining -= gap

    return np.concatenate(pieces)


def place_speech(audio, size, rng, sample_rate, paths, use_context, max_gap,
                 allow_crop=True):
    if len(audio) >= size:
        return fit_window(audio, size, rng, allow_crop), slice(0, size)

    start = int(rng.integers(size - len(audio) + 1))
    end = start + len(audio)
    window = np.zeros(size, dtype=np.float32)
    window[start:end] = audio

    if use_context:
        max_gap_samples = round(max_gap * sample_rate)
        before = max(0, start - int(rng.integers(max_gap_samples + 1)))
        after = min(size, end + int(rng.integers(max_gap_samples + 1)))

        window[:before] = speech_fragment(paths, before, sample_rate, rng, max_gap)
        window[after:] = speech_fragment(paths, size - after, sample_rate, rng, max_gap)

    return window, slice(start, end)


def time_stretch(audio, speed):
    """Basic vectorized phase vocoder: change duration without changing pitch."""
    target = max(1, round(len(audio) / speed))

    if target == len(audio):
        return audio
    if len(audio) < 512:
        # Extremely short clips have too few frames for useful phase tracking.
        return resample(audio, target).astype(np.float32)

    n_fft, hop = 512, 128
    _, _, spectrum = stft(
        audio, nperseg=n_fft, noverlap=n_fft - hop,
        boundary="zeros", padded=True,
    )

    positions = np.arange((target + hop - 1) // hop + 1) * speed
    indices = positions.astype(np.int64)
    fraction = (positions - indices).astype(np.float32)
    padding = max(0, int(indices[-1]) + 2 - spectrum.shape[1])
    spectrum = np.pad(spectrum, ((0, 0), (0, padding)))

    left, right = spectrum[:, indices], spectrum[:, indices + 1]
    magnitude = (1 - fraction) * np.abs(left) + fraction * np.abs(right)

    advance = (2 * np.pi * hop * np.arange(spectrum.shape[0]) / n_fft)[:, None]
    delta = np.angle(right) - np.angle(left) - advance
    delta -= 2 * np.pi * np.round(delta / (2 * np.pi))
    phases = np.concatenate((
        np.angle(spectrum[:, :1]),
        np.angle(spectrum[:, :1]) + np.cumsum((advance + delta)[:, :-1], axis=1),
    ), axis=1)

    stretched = (magnitude * np.exp(1j * phases)).astype(np.complex64)
    _, output = istft(
        stretched, nperseg=n_fft, noverlap=n_fft - hop, boundary=True,
    )
    return output[:target].astype(np.float32, copy=False)


def change_voice(audio, speed, semitones):
    # Combine independent speed and pitch changes into one STFT/ISTFT.
    pitch = 2 ** (semitones / 12)
    target = max(1, round(len(audio) / speed))
    audio = time_stretch(audio, speed / pitch)

    if len(audio) != target:
        audio = resample(audio, target)

    return audio.astype(np.float32, copy=False)


def apply_rir(audio, rir):
    energy = np.linalg.norm(rir)

    if energy < 1e-8:
        return audio

    delay = np.argmax(np.abs(rir))
    reverberated = fftconvolve(audio, rir / energy, mode="full")
    return reverberated[delay:delay + len(audio)]


def rms(audio):
    return float(np.sqrt(np.mean(np.square(audio, dtype=np.float64)))) if len(audio) else 0.0


def active_rms(audio, sample_rate):
    """Estimate level from active 20 ms frames, ignoring quiet padding."""
    frame_size = max(1, round(0.02 * sample_rate))
    frames = np.pad(audio, (0, (-len(audio)) % frame_size)).reshape(-1, frame_size)

    if not len(frames):
        return 0.0

    powers = np.mean(np.square(frames, dtype=np.float64), axis=1)
    active = powers >= powers.max() * 0.01
    return float(np.sqrt(powers[active].mean()))


def mix_noise(audio, noise, snr_db, signal_rms=None):
    if signal_rms is None:
        signal_rms = rms(audio)

    noise_rms = rms(noise)
    if noise_rms > 1e-8:
        audio = audio + noise * (signal_rms / noise_rms) * 10 ** (-snr_db / 20)

    return audio


def filter_microphone(audio, sample_rate, rng, config):
    highpass = sample_value(rng, config["highpass_hz"], 60.0)
    lowpass = min(sample_rate * 0.475, sample_value(rng, config["lowpass_hz"], 6500.0))
    highpass = min(highpass, lowpass * 0.5)
    sos = butter(2, (highpass, lowpass), btype="bandpass", fs=sample_rate, output="sos")
    return sosfilt(sos, audio).astype(np.float32)


def set_recording_level(audio, target_dbfs, sample_rate):
    level = active_rms(audio, sample_rate)
    if level <= 1e-8:
        return audio
    return audio * (10 ** (target_dbfs / 20) / level)


def compress(audio, sample_rate, threshold_dbfs, ratio):
    # Smooth the squared signal over approximately 20 ms before reducing gain.
    coefficient = np.exp(-1 / (0.02 * sample_rate))
    envelope = np.sqrt(np.maximum(0, lfilter(
        [1 - coefficient], [1, -coefficient], audio.astype(np.float64) ** 2,
    )))
    threshold = 10 ** (threshold_dbfs / 20)
    gain = np.minimum(1.0, (threshold / np.maximum(envelope, 1e-8)) ** (1 - 1 / ratio))
    return (audio * gain).astype(np.float32)


def peak_limit(audio):
    return (audio / max(1.0, np.max(np.abs(audio)))).astype(np.float32, copy=False)


def prepare_audio(path, category, datasets, noise_groups, rng, config=CONFIG):
    if category == "mined_negative":
        audio = load_audio(path, config["sample_rate"])
        size = round(config["sample_rate"] * config["window_seconds"])

        if len(audio) != size:
            raise ValueError(f"Incorrect mined sample length: {path}")

        return audio

    if category not in ("positive", "hard_negative", "speech_negative", "noise", "sound_events"):
        raise ValueError(f"Not a training sample category: {category}")

    sample_rate = config["sample_rate"]
    size = round(sample_rate * config["window_seconds"])
    audio = load_audio(path, sample_rate)
    if not len(audio):
        raise ValueError(f"Empty audio file: {path}")

    positive = category == "positive"
    speech = category not in ("noise", "sound_events")
    impulse_source = not speech and noise_group(path) == IMPULSE_GROUP

    if positive and len(audio) > size:
        raise ValueError(f"Positive phrase is longer than the input window: {path}")

    if rng.random() < config["clean_probability"]:
        if impulse_source:
            event, _ = impulse_window(audio, size, sample_rate, rng, config)
            return peak_limit(event)
        return peak_limit(fit_window(audio, size, rng, allow_crop=not positive))

    if speech:
        speed = 1.0
        if rng.random() < config["speed_probability"]:
            low, high = config["speed_range"]
            if positive:
                low = max(low, len(audio) / size)
            if low <= high:
                speed = sample_value(rng, (low, high), 1.0)

        semitones = 0.0
        if rng.random() < config["pitch_probability"]:
            semitones = sample_value(rng, config["pitch_semitones"], 0.0)

        # Only process a useful segment of long negative recordings.
        if not positive:
            max_input = max(1, round(size * speed))
            if len(audio) > max_input:
                audio = fit_window(audio, max_input, rng)

        if speed != 1.0 or semitones != 0.0:
            audio = change_voice(audio, speed, semitones)

        audio, main = place_speech(
            audio, size, rng, sample_rate, datasets["speech_negative"],
            rng.random() < config["extend_probability"],
            config["max_gap_seconds"], allow_crop=not positive,
        )
    else:
        if impulse_source:
            audio, _ = impulse_window(audio, size, sample_rate, rng, config)
        else:
            audio = background_window(audio, size, rng)
        main = slice(0, size)

    if rng.random() < config["rir_probability"]:
        paths = datasets["rir"]
        rir = load_audio(paths[int(rng.integers(len(paths)))], sample_rate)
        audio = apply_rir(audio, rir)

    # Use the same reference for ambient noise and transient sound events.
    signal_rms = active_rms(audio[main], sample_rate)

    if rng.random() < config["noise_probability"]:
        noise = None
        if rng.random() < config["background_speech_probability"]:
            noise = speech_fragment(datasets["speech_negative"], size, sample_rate, rng,
                                    config["max_gap_seconds"])
        else:
            noise_path = random_noise_path(noise_groups, rng)
            if noise_path is not None:
                noise = background_window(load_audio(noise_path, sample_rate), size, rng)

        if noise is not None:
            audio = mix_noise(
                audio, noise, sample_value(rng, config["snr_db"], 20.0),
                signal_rms=signal_rms,
            )

    # An event may occur before, during or after speech, with or without ambience.
    if (noise_groups.get(IMPULSE_GROUP)
            and rng.random() < config["impulse_probability"]):
        audio = mix_impulses(audio, noise_groups, signal_rms, sample_rate, rng, config)

    if rng.random() < config["filter_probability"]:
        audio = filter_microphone(audio, sample_rate, rng, config)

    if rng.random() < config["gain_probability"]:
        audio = set_recording_level(
            audio, sample_value(rng, config["rms_dbfs"], -24.0), sample_rate
        )

    if rng.random() < config["compression_probability"]:
        audio = compress(
            audio, sample_rate,
            sample_value(rng, config["compression_threshold_dbfs"], -23.0),
            sample_value(rng, config["compression_ratio"], 2.0),
        )

    if rng.random() < config["clipping_probability"]:
        limit = np.max(np.abs(audio)) * sample_value(
            rng, config["clipping_peak_fraction"], 0.90
        )
        audio = np.clip(audio, -limit, limit)

    return peak_limit(audio)
