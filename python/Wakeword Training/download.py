from huggingface_hub import snapshot_download


def download_piper_voices():
    snapshot_download(
        repo_id="rhasspy/piper-voices",
        allow_patterns=["en/*"],
        local_dir="data/datasets/piper-voices",
        token=True,
    )

def download_not_wake_words_speech_en():
    snapshot_download(
        repo_id="OpenVoiceOS/not-wake-words-speech-en",
        repo_type="dataset",
        local_dir="data/datasets/not-wake-words-speech-en",
        token=True,
    )

def download_ambient_noises():
    snapshot_download(
        repo_id="Jarbas/ambient_noises",
        repo_type="dataset",
        local_dir="data/datasets/ambient_noises",
        token=True,
    )

def download_MIT_environmental_impulse_responses():
    snapshot_download(
        repo_id="davidscripka/MIT_environmental_impulse_responses",
        repo_type="dataset",
        local_dir="data/datasets/MIT_environmental_impulse_responses",
        token=True,
    )

def download_ESC_50():
    snapshot_download(
        repo_id="Jarbas/ESC-50",
        repo_type="dataset",
        local_dir="data/datasets/ESC-50",
        token=True,
    )


if __name__ == "__main__":
    download_piper_voices()
    download_not_wake_words_speech_en()
    download_ambient_noises()
    download_MIT_environmental_impulse_responses()
    download_ESC_50()