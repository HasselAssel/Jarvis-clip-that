import torch
from torch import nn
from torchaudio.transforms import MelSpectrogram

from dataset import SAMPLE_RATE


MEL_CONFIG = {
    "sample_rate": SAMPLE_RATE,
    "n_fft": 512,
    "win_length": 400,
    "hop_length": 160,
    "n_mels": 40,
    "f_min": 20.0,
    "f_max": 7600.0,
    "power": 2.0,
    "center": False,
    "normalized": False,
    "norm": None,
    "mel_scale": "htk",
}


class LogMelSpectrogram(nn.Module):
    def __init__(self, config=MEL_CONFIG, eps=1e-10):
        super().__init__()
        self.mel = MelSpectrogram(**config)
        self.eps = eps

    def forward(self, waveform):
        mel = self.mel(waveform)
        return mel.clamp_min(self.eps).log().unsqueeze(-3)
