from dataclasses import dataclass


@dataclass
class TrackInfo:
    title: str
    artist: str
    position: float  # 현재 재생 위치 (초)
    is_playing: bool
    duration: float = 0.0  # 전체 재생 길이 (초)
    video_url: str = ""    # 유튜브 등 원본 영상 URL (있을 경우 2단계 직접 조회)

    @property
    def key(self) -> str:
        return f"{self.artist.strip().lower()}::{self.title.strip().lower()}"


@dataclass
class ChapterTrack:
    start_time: float  # 영상 내 트랙 시작 오프셋 (초)
    end_time: float    # 영상 내 트랙 종료 시간 (초)
    title: str
    artist: str

    @property
    def duration(self) -> float:
        return max(0.0, self.end_time - self.start_time)


@dataclass
class AudioMatch:
    title: str
    artist: str
    offset_sec: float          # 인식 완료 시점 기준 곡 내 재생 위치 (초)
    recognized_at_mono: float  # 인식 완료 시점 monotonic 시각
