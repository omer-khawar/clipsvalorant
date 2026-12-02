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
    monkeypatch.setenv("CLIPS_CPU", "1")
    FrameReader._run_ffmpeg(["-i", "whatever.m3u8", "-ss", "4.000"],
                            tmp_path / "f.png")

    args = seen[0]
    assert args.index("-threads") < args.index("-i"), args


def test_this_machines_ffmpeg_accepts_the_option_where_it_has_been_put(
        monkeypatch, tmp_path):
    """Option placement is what this repository has already got wrong once.

    `-ss` had to move after `-i` because ffmpeg 5.1 -- what the deployed image
    has, and not what a developer machine has -- cannot seek into a lone fMP4
    fragment. The failure was silent: nothing written, nothing raised, every
    frame missing and every candidate stuck at "likely". `-threads` before
    `-i` is much older syntax and ought to be safe everywhere, but "ought to"
    is exactly what shipped the last one, so this runs the real binary with
    the real argument shape and insists a frame comes out of it.

    mpeg4 rather than libx264 for the source clip: every ffmpeg build has it,
    and what is under test is the argument, not the codec.
    """
    import shutil
    import subprocess
    if shutil.which("ffmpeg") is None:
        pytest.skip("no ffmpeg on PATH")

    clip = tmp_path / "clip.mp4"
    made = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10",
         "-t", "1", "-c:v", "mpeg4", str(clip)],
        capture_output=True)
    if made.returncode or not clip.exists():
        pytest.skip("this ffmpeg cannot generate a test clip")

    import os
    if (os.cpu_count() or 1) < 2:
        pytest.skip("nothing to throttle on a single-core host")
    monkeypatch.setenv("CLIPS_CPU", "1")
    got = FrameReader._run_ffmpeg(["-i", str(clip), "-ss", "0.5"],
                                  tmp_path / "frame.png")
    assert got is not None, "ffmpeg wrote no frame with the arguments we send"
    assert got.stat().st_size > 1024


def test_the_ocr_engine_is_built_with_the_threads_the_host_will_grant(
        monkeypatch):
    """rapidocr offers no way to pass session options, so the name is swapped.

    Resolved through `_session_options_home` rather than a hardcoded module,
    because the module moved: 1.2.3 keeps `SessionOptions` in a flat `utils`,
    1.4.4 made `utils` a package and builds sessions in
    `utils.infer_engine`. A test that names one of them passes on whichever
    machine it was written on and says nothing about the other.
    """
    pytest.importorskip("rapidocr_onnxruntime")
    from clipsvalorant.vision import _session_options_home, _threads_capped

    home = _session_options_home()
    assert home is not None, "no module here looks like rapidocr's session home"
    monkeypatch.setenv("CLIPS_CPU", "2")
    before = home.SessionOptions
    with _threads_capped():
        opt = home.SessionOptions()
        assert opt.intra_op_num_threads == 2
        assert opt.inter_op_num_threads == 1
    assert home.SessionOptions is before, "left the library patched"


def test_the_session_options_class_is_restored_even_if_the_engine_explodes():
    """A failed load must not leave another library's class replaced.

    An engine that cannot start is a supported outcome - vision reports itself
    unavailable and every candidate stops at "likely". What must not survive
    it is a patched SessionOptions, which would then shape every session built
    anywhere in the process.
    """
    pytest.importorskip("rapidocr_onnxruntime")
    from clipsvalorant.vision import _session_options_home, _threads_capped

    home = _session_options_home()
    assert home is not None
    before = home.SessionOptions
    with pytest.raises(RuntimeError):
        with _threads_capped():
            raise RuntimeError("onnxruntime would not load")
    assert home.SessionOptions is before


def test_both_rapidocr_layouts_are_looked_in_deepest_first():
    """The order is the contract, not just the membership.

    1.4.4's `utils` package re-exports a good deal of what sits under it, so
    if `SessionOptions` ever appears on the package as well, patching the
    package would leave `infer_engine`'s own lookup untouched and the cap
    would silently do nothing. Looking in the module that actually calls it
    first is what makes the patch land.
    """
    from clipsvalorant import vision

    homes = list(vision._SESSION_OPTION_HOMES)
    assert "rapidocr_onnxruntime.utils.infer_engine" in homes
    assert "rapidocr_onnxruntime.utils" in homes
    assert (homes.index("rapidocr_onnxruntime.utils.infer_engine")
            < homes.index("rapidocr_onnxruntime.utils"))


def test_a_rapidocr_that_keeps_session_options_elsewhere_still_gets_an_engine(
        monkeypatch):
    """This is the bug that shipped, and it cost every confirmation.

    The patch read `utils.SessionOptions` unguarded. On the Machine's 1.4.4
    that is an AttributeError, `_load` caught it along with everything else,
    and the scan reported "not reading VODs: no OCR engine" - no traceback,
    no warning, 61 matches checked and nothing above "likely". A host where
    the cap cannot be applied must still read frames, slowly.
    """
    rapidocr = pytest.importorskip("rapidocr_onnxruntime")
    from clipsvalorant import vision

    built: list[int] = []

    class Stub:
        def __init__(self, *_: object, **__: object) -> None:
            built.append(1)

    monkeypatch.setattr(rapidocr, "RapidOCR", Stub)
    monkeypatch.setattr(vision, "_SESSION_OPTION_HOMES",
                        ("rapidocr_onnxruntime.no_such_module_at_all",))
    assert vision.Reader().available is True
    assert built == [1], "the engine was not built"


def test_a_cap_that_raises_costs_speed_and_never_the_engine(monkeypatch):
    """The cap and the engine must not share a failure path.

    Whatever else changes in rapidocr, the fallback has to hold: anything at
    all going wrong while arranging threads leaves us with a working reader
    on the library's own defaults, because a frame read on the wrong number
    of threads is slow and a frame never read is a streamer missed.
    """
    rapidocr = pytest.importorskip("rapidocr_onnxruntime")
    from clipsvalorant import vision

    built: list[int] = []

    class Stub:
        def __init__(self, *_: object, **__: object) -> None:
            built.append(1)

    def explode() -> None:
        raise AttributeError("module 'x.utils' has no attribute 'SessionOptions'")

    monkeypatch.setattr(rapidocr, "RapidOCR", Stub)
    monkeypatch.setattr(vision, "_threads_capped", explode)
    assert vision.Reader().available is True
    assert built == [1]


def test_a_host_honest_about_its_cores_is_left_to_pick_its_own_threads(
        monkeypatch, tmp_path):
    """ffmpeg is better at sizing its own decode than we are.

    The point of the budget is to correct a host that advertises cores it
    will not grant. Where there is nothing to correct, passing `-threads` is
    a change with no justification behind it, and the only thing a change
    with no justification can do to a scan's wall clock is make it worse.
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
    monkeypatch.delenv("CLIPS_CPU", raising=False)
    FrameReader._run_ffmpeg(["-i", "whatever.m3u8"], tmp_path / "f.png")

    assert "-threads" not in seen[0], seen[0]


def test_a_throttled_host_is_the_one_that_gets_the_override(monkeypatch):
    """`throttled` is the whole distinction, so it is worth pinning directly."""
    import os
    monkeypatch.delenv("CLIPS_CPU", raising=False)
    assert not cpu.throttled()
    monkeypatch.setenv("CLIPS_CPU", str(max(1, (os.cpu_count() or 1)) + 1))
    assert not cpu.throttled(), "asking for more than there is is not throttling"
    if (os.cpu_count() or 1) > 1:
        monkeypatch.setenv("CLIPS_CPU", "1")
        assert cpu.throttled()


def test_a_host_granting_one_core_reads_one_frame_at_a_time(monkeypatch):
    """The deployed box, and a Fly Machine either way.

    Reading several frames at once is a laptop's win and a small host's
    liability: four engines on an eighth of an OCPU is the oversubscription
    this whole module exists to prevent, arriving by a different route. One
    reader with one thread is what the program did before any of it existed,
    so there is nothing new that can go wrong there.
    """
    monkeypatch.setenv("CLIPS_CPU", "1")
    assert cpu.readers() == (1, 1)
    monkeypatch.setenv("CLIPS_CPU", "2")
    assert cpu.readers() == (1, 2), "two cores is not two readers' worth"


def test_a_machine_with_cores_to_spare_divides_them_between_readers(monkeypatch):
    """Measured on this twelve-core laptop over the same 48 cached frames,
    byte-identical output in every arm: one reader with twelve threads 0.66
    frames a second, two with six 1.01, four with three 1.15, twelve with one
    1.02. The whole machine is handed out, and never to more readers than the
    table says is worth it."""
    monkeypatch.setenv("CLIPS_CPU", "12")
    assert cpu.readers() == (4, 3)
    monkeypatch.setenv("CLIPS_CPU", "4")
    assert cpu.readers() == (2, 2)
    monkeypatch.setenv("CLIPS_CPU", "64")
    workers, threads = cpu.readers()
    assert workers == cpu.MAX_READERS, "readers grew past what was measured"
    assert workers * threads <= 64
