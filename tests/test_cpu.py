"""What the host grants, and the two libraries that have to be told it.

The failure these pin down is silent and enormous. onnxruntime and ffmpeg both
size their thread pools off the core count, and a throttled instance reports
cores it will not give. Measured through the production Reader, pinned to one
core, eight frames an arm: 2.03s a frame when told the truth and 19.39s when
left to read `os.cpu_count()` - a 9.5x penalty for asking politely. The
deployed box reads a frame in about 13s, which is the same thing happening
there.

So "the thread count is passed" is not a cosmetic contract. Nothing else in
the program notices when it stops being true.
"""

from __future__ import annotations

import pytest

from clipsvalorant import cpu
from clipsvalorant.vod import FrameReader


def test_the_core_count_is_what_an_unconfigured_host_is_assumed_to_grant():
    """A developer machine is honest about its cores, so nothing is needed."""
    import os
    assert cpu.budget() == max(1, os.cpu_count() or 1)


def test_a_host_that_says_what_it_grants_is_believed_over_its_core_count(
        monkeypatch):
    """The whole point: a Fly or Oracle instance is told to say so.

    `nproc` inside the container reports the vCPUs it has been given, not the
    fraction of one it is allowed to run them at, and no API reports the
    second number. Only the operator knows it.
    """
    monkeypatch.setenv("CLIPS_CPU", "1")
    assert cpu.budget() == 1
    monkeypatch.setenv("CLIPS_CPU", "2")
    assert cpu.budget() == 2


@pytest.mark.parametrize("junk", ["", "  ", "0", "-4", "two", "1.5", "all"])
def test_an_unusable_cpu_setting_falls_back_to_the_core_count(monkeypatch, junk):
    """A typo in a deploy environment must not leave a thread pool of zero.

    This runs from `deploy/.env` and `fly secrets`, edited by hand, and a
    pool sized from a bad string would either raise at import or hand
    onnxruntime something it refuses. Falling back is the behaviour that
    cannot make the program worse than not setting it at all.
    """
    monkeypatch.setenv("CLIPS_CPU", junk)
    import os
    assert cpu.budget() == max(1, os.cpu_count() or 1)


def test_ffmpeg_is_told_how_many_threads_it_may_use(monkeypatch, tmp_path):
    """Four decoders each taking the core count is what PREFETCH used to do.

    Decoding ten seconds of 720p60 to reach one frame does get faster with
    threads - 0.26s with twelve against 0.81s with one, measured on a
    generated segment seeking 8.5s in - so on a machine that has them this
    changes nothing. On one that does not, the threads are taken from the OCR
    the frames exist to feed.
    """
    seen: list[list[str]] = []

    class Done:
        returncode = 0

    def fake_run(args, **_):
        seen.append(list(args))
        dest = args[args.index("-y") + 1]
        from pathlib import Path
        Path(dest).write_bytes(b"x" * 2048)
        return Done()

    monkeypatch.setattr("clipsvalorant.vod.subprocess.run", fake_run)
    monkeypatch.setenv("CLIPS_CPU", "3")
    FrameReader._run_ffmpeg(["-i", "whatever.m3u8"], tmp_path / "f.png")

    args = seen[0]
    assert args[args.index("-threads") + 1] == "3"


def test_the_thread_count_reaches_the_decoder_and_not_just_the_encoder(
        monkeypatch, tmp_path):
    """`-threads` before `-i` is an input option; after it, an output one.

    One frame of PNG is not what needs threads - the ten seconds of H.264 in
    front of it is - and an option that lands after `-i` would cap the half
    that costs nothing while leaving the decode taking the whole machine. It
    would also look exactly like a fix.
    """
    seen: list[list[str]] = []

    class Done:
        returncode = 0

    def fake_run(args, **_):
        seen.append(list(args))
        from pathlib import Path
        Path(args[args.index("-y") + 1]).write_bytes(b"x" * 2048)
        return Done()

    monkeypatch.setattr("clipsvalorant.vod.subprocess.run", fake_run)
    FrameReader._run_ffmpeg(["-i", "whatever.m3u8", "-ss", "4.000"],
                            tmp_path / "f.png")

    args = seen[0]
    assert args.index("-threads") < args.index("-i"), args


def test_the_ocr_engine_is_built_with_the_threads_the_host_will_grant(
        monkeypatch):
    """rapidocr offers no way to pass session options, so the class is swapped.

    That is worth a test precisely because it is a monkeypatch: it depends on
    rapidocr building its sessions from the name it imported, which a version
    bump could quietly change into something this no longer reaches. The
    symptom would be a scan that is nine times slower and no error anywhere.
    """
    utils = pytest.importorskip("rapidocr_onnxruntime.utils")
    from clipsvalorant.vision import _threads_capped

    monkeypatch.setenv("CLIPS_CPU", "2")
    before = utils.SessionOptions
    with _threads_capped():
        opt = utils.SessionOptions()
        assert opt.intra_op_num_threads == 2
        assert opt.inter_op_num_threads == 1
    assert utils.SessionOptions is before, "left the library patched"


def test_the_session_options_class_is_restored_even_if_the_engine_explodes(
        monkeypatch):
    """A failed load must not leave another library's class replaced.

    `Reader._load` catches everything, so an engine that cannot start is a
    supported outcome - vision reports itself unavailable and every candidate
    stops at "likely". What must not survive it is a patched SessionOptions,
    which would then shape every session built anywhere in the process.
    """
    utils = pytest.importorskip("rapidocr_onnxruntime.utils")
    from clipsvalorant.vision import _threads_capped

    before = utils.SessionOptions
    with pytest.raises(RuntimeError):
        with _threads_capped():
            raise RuntimeError("onnxruntime would not load")
    assert utils.SessionOptions is before
