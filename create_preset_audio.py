"""
Run this script once inside your project root (C:\\my_online_store):
    python create_preset_audio.py

It creates 4 clean, lightweight, royalty-free pre-installed banner audio tracks
inside static/audio/ so you can pick them directly from Django Admin -> Banner Studio.
"""
import math
import os
import struct
import wave

SAMPLE_RATE = 22050
OUT_DIR = os.path.join("static", "audio")
os.makedirs(OUT_DIR, exist_ok=True)


def write_track(filename, notes, tempo_bpm=120, volume=0.35, waveform="warm"):
    """Synthesizes a smooth musical chime/jingle WAV file using only Python stdlib."""
    beat_sec = 60.0 / tempo_bpm
    samples = []

    for freq, beats in notes:
        num_samples = int(SAMPLE_RATE * beat_sec * beats)
        for i in range(num_samples):
            t = i / SAMPLE_RATE
            # Smooth attack & release envelope (no clicks/pops)
            progress = i / max(1, num_samples - 1)
            env = min(1.0, progress * 14.0) * min(1.0, (1.0 - progress) * 8.0)

            if freq <= 0:
                val = 0.0
            elif waveform == "warm":
                val = (
                    0.65 * math.sin(2 * math.pi * freq * t)
                    + 0.25 * math.sin(2 * math.pi * freq * 2 * t)
                    + 0.10 * math.sin(2 * math.pi * freq * 3 * t)
                )
            elif waveform == "bright":
                val = (
                    0.55 * math.sin(2 * math.pi * freq * t)
                    + 0.30 * math.sin(2 * math.pi * freq * 2 * t)
                    + 0.15 * math.sin(2 * math.pi * freq * 4 * t)
                )
            else:
                val = math.sin(2 * math.pi * freq * t)

            sample_int = int(max(-32767, min(32767, val * env * volume * 32767)))
            samples.append(sample_int)

    out_path = os.path.join(OUT_DIR, filename)
    with wave.open(out_path, "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))

    size_kb = os.path.getsize(out_path) / 1024
    print(f"Created {out_path} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    # 1. Festive Celebration Jingle (Bright major arpeggio)
    write_track(
        "festive_jingle.wav",
        [
            (523.25, 0.5), (659.25, 0.5), (783.99, 0.5), (1046.50, 1.0),
            (783.99, 0.5), (880.00, 0.5), (987.77, 0.5), (1046.50, 1.5),
            (0, 0.5),
            (659.25, 0.5), (783.99, 0.5), (1046.50, 0.5), (1318.51, 1.5),
        ],
        tempo_bpm=140,
        waveform="bright",
    )

    # 2. Mega Sale Upbeat Tune (Energetic promo rhythm)
    write_track(
        "mega_sale.wav",
        [
            (440.00, 0.5), (554.37, 0.5), (659.25, 0.5), (880.00, 0.5),
            (659.25, 0.5), (880.00, 1.0), (0, 0.5),
            (493.88, 0.5), (622.25, 0.5), (739.99, 0.5), (987.77, 0.5),
            (880.00, 1.5),
        ],
        tempo_bpm=155,
        waveform="bright",
    )

    # 3. Soft Premium Store Ambience (Gentle lounge tones)
    write_track(
        "soft_store.wav",
        [
            (261.63, 1.5), (329.63, 1.5), (392.00, 1.5), (493.88, 1.5),
            (440.00, 1.5), (392.00, 1.5), (329.63, 2.0),
        ],
        tempo_bpm=95,
        volume=0.25,
        waveform="sine",
    )

    # 4. Welcome Store Chime (Short pleasant notification melody)
    write_track(
        "welcome_chime.wav",
        [
            (587.33, 0.5), (739.99, 0.5), (880.00, 0.75), (1174.66, 1.5),
            (0, 1.0),
        ],
        tempo_bpm=125,
        waveform="warm",
    )

    print("\nAll 4 pre-installed banner audio tracks are ready in static/audio/!")
