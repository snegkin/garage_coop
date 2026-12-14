"""
Видео из архива регистратора Xiongmai: поток, который отдаёт
DvripClient.download, превращается в .mp4 нужного отрезка без перекодирования.

Формат потока (проверено на NBD88X09S-KL Восхода 12.12.2026, сверено с
открытыми разборами XMeye): последовательность пакетов, каждый — служебный
заголовок 00 00 01 XX и полезные данные:
  FC — I-кадр: 16 байт заголовка; [4] — кодек (младшие 4 бита: 2 — H.264,
       3 — H.265), [5] — кадров в секунду, [8:12] — время кадра, [12:16] — длина;
  FD — P-кадр: 8 байт, [4:8] — длина;
  FA — звук: 8 байт, [4] — кодек (0x0E — G.711 A-law, 0x0A — μ-law), [6:8] — длина;
  F9 — служебная информация: 8 байт, [6:8] — длина (пропускается).
Внутри кадров — обычный поток H.264/H.265 (Annex B), его ffmpeg и упаковывает.
Время I-кадра — местное время регистратора, упакованное по битам:
год-2000 (6) | месяц (4) | день (5) | час (5) | минута (6) | секунда (6).

Выгрузка по времени (ByTime) отдаёт блоки диска: начинаются не с начала кадра
и с запасом до и после — extract() находит первый I-кадр, отбрасывает всё
раньше последнего I-кадра не позже начала запроса и всё после конца.
"""
import datetime as dt
import mmap
import os
import struct
import subprocess
from dataclasses import dataclass, field

SYNC = b"\x00\x00\x01"
I_FRAME, P_FRAME, AUDIO, INFO = 0xFC, 0xFD, 0xFA, 0xF9
VIDEO_CODECS = {2: "h264", 3: "hevc"}
AUDIO_CODECS = {0x0E: "alaw", 0x0A: "mulaw"}
# Перерыв между соседними I-кадрами больше этого — пропуск в записи
# (регистратор был выключен, как 12.12.2026 20:05–22:40). Обычно I-кадр
# каждые ~4 с.
GAP_SECONDS = 30
# Длина больше — не заголовок, а похожие байты внутри мусора (после
# пересинхронизации): кадр 2304×1296 у Восхода — сотни КБ, звук — 320 байт.
MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_AUDIO_BYTES = 8192


def decode_time(value: int) -> dt.datetime | None:
    try:
        return dt.datetime(
            2000 + (value >> 26), (value >> 22) & 0xF, (value >> 17) & 0x1F,
            (value >> 12) & 0x1F, (value >> 6) & 0x3F, value & 0x3F,
        )
    except ValueError:
        return None


def encode_time(when: dt.datetime) -> int:
    """Обратное decode_time — для тестов и самопроверки."""
    return ((when.year - 2000) << 26 | when.month << 22 | when.day << 17
            | when.hour << 12 | when.minute << 6 | when.second)


@dataclass
class Packet:
    kind: int
    start: int  # начало полезных данных в буфере
    end: int
    time: dt.datetime | None = None
    codec: int | None = None
    fps: int | None = None


def _header(buf, i: int) -> tuple[int, int, Packet] | None:
    """(длина заголовка, длина данных, пакет) или None, если по смещению i
    не заголовок или он не помещается в буфер."""
    if buf[i:i + 3] != SYNC or i + 8 > len(buf):
        return None
    kind = buf[i + 3]
    if kind == I_FRAME:
        if i + 16 > len(buf):
            return None
        (stamp,) = struct.unpack_from("<I", buf, i + 8)
        (length,) = struct.unpack_from("<I", buf, i + 12)
        when = decode_time(stamp)
        if when is None or length > MAX_FRAME_BYTES:
            return None
        return 16, length, Packet(kind, i + 16, i + 16 + length, when, buf[i + 4] & 0xF, buf[i + 5])
    if kind == P_FRAME:
        (length,) = struct.unpack_from("<I", buf, i + 4)
        if length > MAX_FRAME_BYTES:
            return None
        return 8, length, Packet(kind, i + 8, i + 8 + length)
    if kind in (AUDIO, INFO):
        (length,) = struct.unpack_from("<H", buf, i + 6)
        if length > MAX_AUDIO_BYTES:
            return None
        return 8, length, Packet(kind, i + 8, i + 8 + length, codec=buf[i + 4])
    return None


def iter_packets(buf):
    """Пакеты по порядку. Мусор (начало блока диска, обрыв) пропускается до
    следующего I-кадра; оборванный последний пакет отбрасывается."""
    i = buf.find(SYNC + bytes([I_FRAME]))
    while 0 <= i < len(buf):
        parsed = _header(buf, i)
        if parsed is None or parsed[2].end > len(buf):
            if parsed is not None:  # пакет не дописан до конца выгрузки
                return
            i = buf.find(SYNC + bytes([I_FRAME]), i + 1)
            continue
        _hl, _length, packet = parsed
        yield packet
        i = packet.end


@dataclass
class Extracted:
    video_codec: str | None = None
    fps: int | None = None
    audio_codec: str | None = None
    video_bytes: int = 0
    audio_bytes: int = 0
    # Непрерывные куски записи [(начало, конец)] по времени I-кадров — для
    # оплаты только записанного и подписи «пропуск в записи» в запросе.
    segments: list[tuple[dt.datetime, dt.datetime]] = field(default_factory=list)

    @property
    def recorded_seconds(self) -> int:
        return int(sum((e - b).total_seconds() for b, e in self.segments))


def extract(src_path: str, begin: dt.datetime, end: dt.datetime, video_out, audio_out) -> Extracted:
    """Кадры и звук за [begin, end] из файла выгрузки — в video_out/audio_out
    (бинарные файлы с seek/truncate). Начинает с последнего I-кадра не позже
    begin (иначе первые секунды не декодируются), кончает на первом I-кадре
    позже end."""
    result = Extracted()
    if os.path.getsize(src_path) == 0:
        return result
    with open(src_path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf:
        writing = False
        last_key: dt.datetime | None = None
        for packet in iter_packets(buf):
            if packet.kind == I_FRAME:
                if packet.time > end:
                    break
                if packet.time <= begin:
                    # Более поздний I-кадр до начала — начать заново с него.
                    for out in (video_out, audio_out):
                        out.seek(0)
                        out.truncate()
                    result.video_bytes = result.audio_bytes = 0
                    result.segments = []
                    last_key = None
                writing = True
                result.video_codec = result.video_codec or VIDEO_CODECS.get(packet.codec)
                result.fps = result.fps or packet.fps
                if last_key is None or (packet.time - last_key).total_seconds() > GAP_SECONDS \
                        or packet.time < last_key:
                    result.segments.append((packet.time, packet.time))
                else:
                    result.segments[-1] = (result.segments[-1][0], packet.time)
                last_key = packet.time
            if not writing:
                continue
            if packet.kind in (I_FRAME, P_FRAME):
                video_out.write(buf[packet.start:packet.end])
                result.video_bytes += packet.end - packet.start
            elif packet.kind == AUDIO:
                codec = AUDIO_CODECS.get(packet.codec)
                if codec and result.audio_codec in (None, codec):
                    result.audio_codec = codec
                    audio_out.write(buf[packet.start:packet.end])
                    result.audio_bytes += packet.end - packet.start
    # Кусок записи тянется до begin/end запроса, если кадры есть по обе стороны.
    if result.segments:
        first_b, first_e = result.segments[0]
        result.segments[0] = (max(first_b, begin), first_e)
        last_b, last_e = result.segments[-1]
        result.segments[-1] = (last_b, min(max(last_e, last_b), end))
        result.segments = [(b, e) for b, e in result.segments if e > b]
    return result


def mp4_command(info: Extracted, video_path: str, audio_path: str | None, out_path: str,
                ffmpeg: str = "ffmpeg") -> list[str]:
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-framerate", str(info.fps or 25), "-f", info.video_codec or "hevc", "-i", video_path]
    with_audio = bool(audio_path and info.audio_codec and info.audio_bytes)
    if with_audio:
        cmd += ["-f", info.audio_codec, "-ar", "8000", "-ac", "1", "-i", audio_path, "-map", "0:v", "-map", "1:a"]
    cmd += ["-c:v", "copy"]
    if (info.video_codec or "hevc") == "hevc":
        cmd += ["-tag:v", "hvc1"]  # иначе QuickTime/iPhone не откроют
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "32k"]
    cmd += ["-movflags", "+faststart", out_path]
    return cmd


class NoFrames(ValueError):
    """В выгрузке нет кадров: за интервал записи нет (а не обрыв связи)."""


def to_mp4(src_path: str, begin: dt.datetime, end: dt.datetime, out_path: str,
           ffmpeg: str = "ffmpeg", timeout: int = 600) -> Extracted:
    """Файл выгрузки → .mp4 отрезка [begin, end]. Промежуточные потоки — рядом
    с out_path, удаляются после сборки. Нет кадров — ValueError."""
    video_path, audio_path = out_path + ".video", out_path + ".audio"
    try:
        with open(video_path, "wb") as v, open(audio_path, "wb") as a:
            info = extract(src_path, begin, end, v, a)
        if not info.video_bytes:
            raise NoFrames("за этот интервал в записи нет кадров")
        result = subprocess.run(mp4_command(info, video_path, audio_path, out_path, ffmpeg),
                                capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg завершился с кодом {result.returncode}: {result.stderr.strip()[-300:]}")
        return info
    finally:
        for path in (video_path, audio_path):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
