"""Home Assistant native voice integration (STT / Assist / TTS / Mac mic & afplay)."""

from .audio import MacAudioPlayer, MacMicRecorder, TTSAudioCache
from .ha_client import AssistResult, HaVoiceClient, STTResult, TTSAudio
from .service import HaVoiceService
from .xiaoai import XiaoaiSpeakerConfig, clean_xiaoai_speech_text

__all__ = [
    "AssistResult",
    "HaVoiceClient",
    "HaVoiceService",
    "MacAudioPlayer",
    "MacMicRecorder",
    "STTResult",
    "TTSAudio",
    "TTSAudioCache",
    "XiaoaiSpeakerConfig",
    "clean_xiaoai_speech_text",
]
