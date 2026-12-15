from huggingface_hub import snapshot_download

def download_voice_models():
    snapshot_download(
        repo_id="rhasspy/piper-voices",
        allow_patterns=["en/*"],
        local_dir="voice_models",
    )

if __name__ == "__main__":
    download_voice_models()