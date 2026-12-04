from __future__ import annotations

import os
import sys
import threading
import time

import numpy as np
from PySide6.QtCore import QObject, Signal

from .models import Exercise
from .music import PitchObservation, frequency_to_midi, midi_to_frequency


SAMPLE_RATE = 48_000

# The sounddevice wheel ships separate PortAudio DLLs.  The ASIO-enabled one
# still includes MME, DirectSound, WASAPI, and WDM-KS, so use it by default on
# Windows to make professional interfaces available without launch-time flags.
if sys.platform == "win32":
    os.environ.setdefault("SD_ENABLE_ASIO", "1")


def list_audio_devices() -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    import sounddevice as sd

    inputs: list[tuple[int, str]] = []
    outputs: list[tuple[int, str]] = []
    host_apis = sd.query_hostapis()
    for index, device in enumerate(sd.query_devices()):
        host_name = host_apis[device["hostapi"]]["name"]
        label = f"{device['name']} [{host_name}]"
        if device["max_input_channels"] > 0:
            inputs.append((index, label))
        if device["max_output_channels"] > 0:
            outputs.append((index, label))
    return inputs, outputs


def compensate_input_latency(elapsed: float, latency: float) -> float:
    """Map callback delivery time back to the estimated ADC capture time."""
    if not np.isfinite(latency):
        latency = 0.0
    return max(0.0, elapsed - max(0.0, latency))


def rms_to_level(rms: float) -> float:
    """Map RMS amplitude to a 0..1 meter value over a -60..0 dB range."""
    if not np.isfinite(rms) or rms <= 0:
        return 0.0
    decibels = 20.0 * np.log10(max(rms, 1e-6))
    return float(np.clip((decibels + 60.0) / 60.0, 0.0, 1.0))


def _pluck(frequency: float, duration: float, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    count = max(1, int(duration * sample_rate))
    t = np.arange(count, dtype=np.float32) / sample_rate
    # A compact guitar-like additive synth, deliberately dependency-free.
    wave = (
        np.sin(2 * np.pi * frequency * t)
        + 0.42 * np.sin(2 * np.pi * frequency * 2 * t + 0.2)
        + 0.18 * np.sin(2 * np.pi * frequency * 3 * t + 0.5)
    )
    attack = np.minimum(1.0, t / 0.006)
    envelope = attack * np.exp(-4.3 * t / max(duration, 0.1))
    return (wave * envelope * 0.18).astype(np.float32)


def _click(accent: bool, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    duration = 0.055 if accent else 0.035
    t = np.arange(int(duration * sample_rate), dtype=np.float32) / sample_rate
    frequency = 1760.0 if accent else 1180.0
    return (np.sin(2 * np.pi * frequency * t) * np.exp(-70 * t) * (0.65 if accent else 0.45)).astype(np.float32)


def render_note_preview(
    midi_notes: list[int],
    *,
    duration: float = 0.55,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Render notes as one simultaneous, normalized editor preview."""
    audio = np.zeros(max(1, int(duration * sample_rate)), dtype=np.float32)
    for midi_note in midi_notes:
        sound = _pluck(midi_to_frequency(midi_note), duration, sample_rate)
        audio[:len(sound)] += sound
    peak = float(np.max(np.abs(audio)))
    if peak > 0.95:
        audio *= 0.95 / peak
    return audio


def render_practice_interval(
    bpm: int,
    beats_per_bar: int,
    *,
    silent_bars: int = 2,
    click_bars: int = 1,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Render silent recovery bars followed by count-in click bars."""
    beat_seconds = 60.0 / bpm
    silent_beats = max(0, silent_bars) * beats_per_bar
    total_beats = silent_beats + max(0, click_bars) * beats_per_bar
    audio = np.zeros(max(1, int(total_beats * beat_seconds * sample_rate)), dtype=np.float32)
    for beat in range(silent_beats, total_beats):
        start = int(beat * beat_seconds * sample_rate)
        sound = _click((beat - silent_beats) % beats_per_bar == 0, sample_rate)
        end = min(len(audio), start + len(sound))
        audio[start:end] += sound[:end - start]
    return audio


def playback_end_step(exercise: Exercise, start_step: int = 0) -> int | None:
    """Return the end of the last note that starts at or after start_step."""
    ends = [
        note.step + max(1, note.duration_steps)
        for note in exercise.notes
        if note.step >= start_step
    ]
    return max(ends, default=None)


def render_exercise(
    exercise: Exercise,
    bpm: int,
    *,
    count_in_beats: int = 4,
    silent_count_in_beats: int = 0,
    include_notes: bool = True,
    sample_rate: int = SAMPLE_RATE,
    start_step: int = 0,
    silent_click_steps: set[int] | None = None,
) -> np.ndarray:
    start_step = min(max(0, start_step), exercise.total_steps)
    end_step = playback_end_step(exercise, start_step) or start_step
    beat_seconds = 60.0 / bpm
    step_seconds = beat_seconds / exercise.steps_per_beat
    body_seconds = (end_step - start_step) * step_seconds
    total_seconds = count_in_beats * beat_seconds + body_seconds + 0.5
    audio = np.zeros(int(total_seconds * sample_rate), dtype=np.float32)

    silent_count_in_beats = min(max(0, silent_count_in_beats), count_in_beats)
    for beat in range(silent_count_in_beats, count_in_beats):
        start = int(beat * beat_seconds * sample_rate)
        sound = _click(beat % exercise.beats_per_bar == 0, sample_rate)
        audio[start:start + len(sound)] += sound

    first_beat_step = (
        (start_step + exercise.steps_per_beat - 1) // exercise.steps_per_beat
    ) * exercise.steps_per_beat
    body_offset = count_in_beats * beat_seconds
    silent_click_steps = silent_click_steps or set()
    for step in range(first_beat_step, end_step, exercise.steps_per_beat):
        if step in silent_click_steps:
            continue
        start = int((body_offset + (step - start_step) * step_seconds) * sample_rate)
        beat = step // exercise.steps_per_beat
        sound = _click(beat % exercise.beats_per_bar == 0, sample_rate)
        audio[start:start + len(sound)] += sound

    if include_notes:
        for note in exercise.notes:
            if note.step < start_step:
                continue
            start = int((body_offset + (note.step - start_step) * step_seconds) * sample_rate)
            duration = max(0.12, note.duration_steps * step_seconds * 0.88)
            sound = _pluck(midi_to_frequency(note.midi_note), duration, sample_rate)
            end = min(len(audio), start + len(sound))
            audio[start:end] += sound[:end - start]
    peak = float(np.max(np.abs(audio)))
    if peak > 0.95:
        audio *= 0.95 / peak
    return audio


def detect_pitch(samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> tuple[float | None, float]:
    """Return fundamental frequency and a normalized autocorrelation confidence."""
    signal = np.asarray(samples, dtype=np.float32).reshape(-1)
    signal = signal - float(np.mean(signal))
    rms = float(np.sqrt(np.mean(signal * signal)))
    if len(signal) < 512 or rms < 0.006:
        return None, 0.0
    signal *= np.hanning(len(signal)).astype(np.float32)
    size = 1 << (len(signal) * 2 - 1).bit_length()
    spectrum = np.fft.rfft(signal, size)
    corr = np.fft.irfft(spectrum * np.conj(spectrum))[:len(signal)]
    corr /= max(float(corr[0]), 1e-9)
    min_lag = max(1, int(sample_rate / 1200.0))
    max_lag = min(len(corr) - 1, int(sample_rate / 65.0))
    region = corr[min_lag:max_lag]
    if not len(region):
        return None, 0.0
    # Choose the first strong local maximum to reduce octave errors.
    peak_value = float(np.max(region))
    threshold = max(0.35, peak_value * 0.86)
    candidates = np.where((region[1:-1] > region[:-2]) & (region[1:-1] >= region[2:]) & (region[1:-1] >= threshold))[0] + 1
    peak = int(candidates[0]) if len(candidates) else int(np.argmax(region))
    lag = peak + min_lag
    confidence = float(corr[lag])
    if confidence < 0.25:
        return None, confidence
    refined_lag = float(lag)
    if 1 <= lag < len(corr) - 1:
        left, center, right = corr[lag - 1], corr[lag], corr[lag + 1]
        denominator = left - 2 * center + right
        if abs(denominator) > 1e-9:
            correction = float(0.5 * (left - right) / denominator)
            # The selected peak can be at the edge of the search region.  In
            # that case the point just outside the region can make parabolic
            # interpolation explode far beyond the neighboring samples.
            if np.isfinite(correction) and abs(correction) <= 1.0:
                refined_lag += correction
    frequency = sample_rate / refined_lag
    if not np.isfinite(frequency) or not 65.0 <= frequency <= 1200.0:
        return None, confidence
    return frequency, confidence


class AttackPitchTracker:
    """Detect plucks and estimate pitch from samples captured after the attack.

    The attack timestamp is retained while pitch analysis waits for a clean
    post-attack window. A sustained tone therefore cannot create periodic
    observations for later score positions.
    """

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        analysis_samples: int = 4096,
        confidence_threshold: float = 0.32,
    ) -> None:
        self.sample_rate = sample_rate
        self.analysis_samples = analysis_samples
        self.confidence_threshold = confidence_threshold
        self.previous_rms = 0.0
        self.last_attack_time = -1.0
        self.pending_attack_time: float | None = None
        self.pending_rms = 0.0
        self.pending_samples = np.empty(0, dtype=np.float32)

    def process(self, samples: np.ndarray, chunk_start_time: float) -> PitchObservation | None:
        chunk = np.asarray(samples, dtype=np.float32).reshape(-1)
        if not len(chunk):
            return None
        rms = float(np.sqrt(np.mean(chunk * chunk)))
        duration = len(chunk) / self.sample_rate
        midpoint = chunk_start_time + duration / 2.0
        attack = (
            self.pending_attack_time is None
            and midpoint - self.last_attack_time >= 0.08
            and rms > max(0.009, self.previous_rms * 1.35)
        )
        result = None
        if attack:
            self.pending_attack_time = midpoint
            self.pending_rms = rms
            self.pending_samples = np.empty(0, dtype=np.float32)
            self.last_attack_time = midpoint
        elif self.pending_attack_time is not None:
            # The callback containing the rise can still be dominated by the
            # preceding note. Use only callbacks captured after that rise.
            self.pending_samples = np.concatenate((self.pending_samples, chunk))
            if len(self.pending_samples) >= self.analysis_samples:
                window = self.pending_samples[:self.analysis_samples]
                frequency, confidence = detect_pitch(window, self.sample_rate)
                if frequency is not None and confidence >= self.confidence_threshold:
                    result = PitchObservation(
                        self.pending_attack_time,
                        frequency_to_midi(frequency),
                        confidence,
                        self.pending_rms,
                    )
                self.pending_attack_time = None
                self.pending_samples = np.empty(0, dtype=np.float32)
        self.previous_rms = self.previous_rms * 0.7 + rms * 0.3
        return result


class AudioEngine(QObject):
    position_changed = Signal(int)
    playback_finished = Signal(list, bool)
    error = Signal(str)
    metronome_changed = Signal(bool)
    observation_detected = Signal(float, float, float)
    input_latency_changed = Signal(float)
    input_level_changed = Signal(float)
    input_monitor_error = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._metronome_thread: threading.Thread | None = None
        self._metronome_stop = threading.Event()
        self._input_monitor_thread: threading.Thread | None = None
        self._input_monitor_stop = threading.Event()

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def play(
        self,
        exercise: Exercise,
        bpm: int,
        output_device: int | None,
        *,
        input_device: int | None = None,
        assess: bool = False,
        include_notes: bool = True,
        count_in_beats: int = 4,
        silent_count_in_beats: int = 0,
        start_step: int = 0,
        timing_offset: float = 0.0,
        silent_click_steps: set[int] | None = None,
    ) -> None:
        if self.busy:
            return
        self.stop_metronome()
        self.stop_input_monitor()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._play_worker,
            args=(
                exercise, bpm, output_device, input_device, assess, include_notes,
                count_in_beats, silent_count_in_beats, start_step, timing_offset,
                silent_click_steps,
            ),
            daemon=True,
        )
        self._thread.start()

    def _play_worker(
        self,
        exercise: Exercise,
        bpm: int,
        output_device: int | None,
        input_device: int | None,
        assess: bool,
        include_notes: bool,
        count_in_beats: int,
        silent_count_in_beats: int,
        start_step: int,
        timing_offset: float,
        silent_click_steps: set[int] | None,
    ) -> None:
        import sounddevice as sd

        observations: list[PitchObservation] = []
        failed = False
        stream = None
        started = time.monotonic()
        tracker = AttackPitchTracker()
        analysis_error_reported = False
        input_latency = 0.0
        capture_enabled = threading.Event()

        def input_callback(indata, frames, time_info, status) -> None:  # noqa: ANN001
            nonlocal analysis_error_reported
            if status or not capture_enabled.is_set():
                return
            try:
                chunk = np.asarray(indata[:, 0], dtype=np.float32).copy()
                rms = float(np.sqrt(np.mean(chunk * chunk)))
                self.input_level_changed.emit(rms_to_level(rms))
                callback_latency = input_latency
                try:
                    measured = float(time_info.currentTime - time_info.inputBufferAdcTime)
                    if np.isfinite(measured) and measured >= 0:
                        callback_latency = measured
                except (AttributeError, TypeError, ValueError):
                    pass
                chunk_start = compensate_input_latency(
                    time.monotonic() - started, callback_latency
                )
                observation = tracker.process(chunk, chunk_start)
                if observation is not None:
                    corrected = PitchObservation(
                        max(0.0, observation.time - timing_offset),
                        observation.midi,
                        observation.confidence,
                        observation.rms,
                    )
                    observations.append(corrected)
                    self.observation_detected.emit(
                        corrected.time, corrected.midi, corrected.confidence
                    )
            except Exception as exc:
                # Exceptions escaping a PortAudio callback are rendered as a
                # Python-CFFI error dialog and leave the session half-alive.
                if not analysis_error_reported:
                    analysis_error_reported = True
                    self._stop.set()
                    self.error.emit(f"入力音声の解析に失敗しました: {exc}")

        try:
            audio = render_exercise(
                exercise, bpm, count_in_beats=count_in_beats,
                silent_count_in_beats=silent_count_in_beats,
                include_notes=include_notes, sample_rate=SAMPLE_RATE, start_step=start_step,
                silent_click_steps=silent_click_steps,
            )
            if assess:
                stream = sd.InputStream(
                    device=input_device, channels=1, samplerate=SAMPLE_RATE,
                    blocksize=1024, callback=input_callback,
                )
                stream.start()
                latency_value = stream.latency
                input_latency = float(latency_value[0] if isinstance(latency_value, tuple) else latency_value)
                self.input_latency_changed.emit(input_latency)
            started = time.monotonic()
            capture_enabled.set()
            sd.play(audio, samplerate=SAMPLE_RATE, device=output_device, blocking=False)
            step_seconds = 60.0 / bpm / exercise.steps_per_beat
            body_start = count_in_beats * 60.0 / bpm
            end_step = playback_end_step(exercise, start_step) or start_step
            last_step = -2
            while sd.get_stream().active and not self._stop.is_set():
                elapsed = time.monotonic() - started
                if elapsed < body_start:
                    count_beat = int(elapsed / (60.0 / bpm))
                    step = min(-1, count_beat - count_in_beats)
                else:
                    step = min(
                        end_step - 1,
                        start_step + int((elapsed - body_start) / step_seconds),
                    )
                if step != last_step:
                    self.position_changed.emit(step)
                    last_step = step
                time.sleep(0.015)
            sd.stop()
        except Exception as exc:  # PortAudio errors need to reach the GUI.
            failed = True
            self.error.emit(str(exc))
        finally:
            if stream is not None:
                stream.stop()
                stream.close()
            self.input_level_changed.emit(0.0)
            self.position_changed.emit(-1)
            self.playback_finished.emit(observations, self._stop.is_set() or failed)

    def stop(self) -> None:
        self._stop.set()
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass

    def play_interval(
        self,
        bpm: int,
        beats_per_bar: int,
        output_device: int | None,
    ) -> None:
        """Play the two-bar rest and one-bar count-in between menu items."""
        if self.busy:
            return
        self.stop_metronome()
        self.stop_input_monitor()
        self._stop.clear()

        def worker() -> None:
            import sounddevice as sd

            failed = False
            try:
                audio = render_practice_interval(bpm, beats_per_bar)
                sd.play(audio, samplerate=SAMPLE_RATE, device=output_device, blocking=False)
                while sd.get_stream().active and not self._stop.wait(0.015):
                    pass
                sd.stop()
            except Exception as exc:
                failed = True
                self.error.emit(str(exc))
            finally:
                self.position_changed.emit(-1)
                self.playback_finished.emit([], self._stop.is_set() or failed)

        self._thread = threading.Thread(target=worker, daemon=True)
        self._thread.start()

    def preview_notes(self, midi_notes: list[int], output_device: int | None) -> None:
        """Play a short editor audition without blocking the GUI thread."""
        if self.busy or not midi_notes:
            return
        notes = list(midi_notes)

        def worker() -> None:
            try:
                import sounddevice as sd

                audio = render_note_preview(notes)
                sd.play(audio, samplerate=SAMPLE_RATE, device=output_device, blocking=False)
            except Exception as exc:
                self.error.emit(str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def start_input_monitor(self, input_device: int | None) -> None:
        if self.busy:
            return
        self.stop_input_monitor()
        self._input_monitor_stop.clear()

        def worker() -> None:
            import sounddevice as sd

            def callback(indata, frames, time_info, status) -> None:  # noqa: ANN001
                if status:
                    return
                chunk = np.asarray(indata[:, 0], dtype=np.float32)
                rms = float(np.sqrt(np.mean(chunk * chunk)))
                self.input_level_changed.emit(rms_to_level(rms))

            try:
                with sd.InputStream(
                    device=input_device,
                    channels=1,
                    samplerate=SAMPLE_RATE,
                    blocksize=1024,
                    callback=callback,
                ):
                    self._input_monitor_stop.wait()
            except Exception as exc:
                if not self._input_monitor_stop.is_set():
                    self.input_monitor_error.emit(str(exc))
            finally:
                self.input_level_changed.emit(0.0)

        self._input_monitor_thread = threading.Thread(target=worker, daemon=True)
        self._input_monitor_thread.start()

    def stop_input_monitor(self) -> None:
        self._input_monitor_stop.set()
        thread = self._input_monitor_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        self._input_monitor_thread = None
        self.input_level_changed.emit(0.0)

    def start_metronome(self, bpm: int, beats_per_bar: int, output_device: int | None) -> None:
        if self._metronome_thread and self._metronome_thread.is_alive():
            return
        self._metronome_stop.clear()

        def worker() -> None:
            import sounddevice as sd
            beat = 0
            next_beat = time.monotonic()
            try:
                while not self._metronome_stop.is_set():
                    now = time.monotonic()
                    if now >= next_beat:
                        sd.play(_click(beat % beats_per_bar == 0), SAMPLE_RATE, device=output_device, blocking=False)
                        beat += 1
                        next_beat += 60.0 / bpm
                    self._metronome_stop.wait(max(0.001, min(0.02, next_beat - now)))
            except Exception as exc:
                self.error.emit(str(exc))
            finally:
                sd.stop()
                self.metronome_changed.emit(False)

        self._metronome_thread = threading.Thread(target=worker, daemon=True)
        self._metronome_thread.start()
        self.metronome_changed.emit(True)

    def stop_metronome(self) -> None:
        self._metronome_stop.set()
        thread = self._metronome_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.25)

