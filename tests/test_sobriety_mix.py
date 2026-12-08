"""Mixes: ffmpeg arguments, the two-file flow, cleanup. One real ffmpeg run if present."""

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sobriety import bot as bot_module
from sobriety import mixer
from sobriety.api import ApiError, FileTooBig, NetworkError
from sobriety.bot import Bot
from sobriety.media import MAX_FILE, MixService, extract
from sobriety.mixer import FORMATS, MixError, build, make_mix, plan
from sobriety.settings import Binding, Settings, Subject
from sobriety.store import Store
from tests.test_sobriety import MONDAY, FakeApi, message

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def test_plan_concat_targets_24_seconds_and_trims_long_tracks():
    la, lb, total = plan("concat", 200, 300)
    assert (la, lb) == (13.5, 13.5) and total == 24.0


def test_plan_rejects_short_tracks_and_unknown_mode():
    with pytest.raises(MixError):
        plan("concat", 5, 5)
    with pytest.raises(MixError):
        plan("overlay", 10, 8)
    with pytest.raises(MixError):
        plan("overlay", 10, 100)  # the first track (music) sets the length
    with pytest.raises(MixError):
        plan("overlay", 100, 0.2)  # too short to loop
    with pytest.raises(MixError):
        plan("echo", 100, 100)


def test_plan_overlay_is_capped_at_30_seconds():
    assert plan("overlay", 400, 20) == (30.0, 30.0, 30.0)
    assert plan("overlay", 16, 400) == (16, 16, 16)  # music sets the length
    assert plan("overlay", 16, 16)[2] == 16


def test_concat_arguments():
    args, total = build(
        "concat", Path("/w/a"), Path("/w/b"), Path("/w/o.mp3"), 100, 100
    )
    graph = args[args.index("-filter_complex") + 1]
    assert total == 24.0 and args[0] == "ffmpeg"
    assert graph.count("loudnorm=I=-16:TP=-1.5:LRA=11") == 2
    assert "acrossfade=d=3" in graph
    assert args.count("-i") == 2 and args.count("-protocol_whitelist") == 2
    assert args[args.index("-t") + 1] == "13.50"
    assert args[-1] == "/w/o.mp3" and "-vn" in args and "-nostdin" in args


def overlay(dur_a, dur_b):
    args, total = build("overlay", Path("a"), Path("b"), Path("o.mp3"), dur_a, dur_b)
    return args, total, args[args.index("-filter_complex") + 1]


def test_overlay_loops_a_short_second_track_over_the_whole_mix():
    args, total, graph = overlay(100, 4)
    assert total == 30.0
    # -stream_loop sits on the second input only, before its -t and -i
    pos = args.index("-stream_loop")
    assert args.count("-stream_loop") == 1 and args[pos + 1] == "-1"
    assert args[pos + 2 :][:4] == ["-t", "30.00", "-i", "b"]
    assert pos > args.index("a")
    # the whitelists still guard both inputs
    assert (
        args.count("-protocol_whitelist") == 2 and args.count("-format_whitelist") == 2
    )
    assert args[args.index("-map") - 1] == "30.00"


def test_overlay_levels_bed_under_foreground_on_top():
    _, _, graph = overlay(100, 4)
    assert mixer.BED_GAIN < mixer.TOP_GAIN == 1.0
    assert graph.index("[0:a]") < graph.index("volume=0.6") < graph.index("[x]")
    assert graph.index("[1:a]") < graph.index("volume=1[y]") < graph.index("amix")
    assert "amix=inputs=2" in graph and "normalize=0" in graph
    assert "alimiter=limit=0.89:level=0" in graph  # no auto level-up to 0 dBFS


def test_overlay_does_not_loop_a_second_track_that_is_long_enough():
    args, total, _ = overlay(100, 50)
    assert "-stream_loop" not in args and total == 30.0
    assert args[args.index("-i", args.index("-i") + 1) - 1] == "30.00"  # trimmed
    args, total, _ = overlay(20, 20)
    assert "-stream_loop" not in args and total == 20


def test_concat_is_untouched_by_the_overlay_rework():
    args, _ = build("concat", Path("a"), Path("b"), Path("o.mp3"), 100, 50)
    assert "-stream_loop" not in args
    assert "volume" not in args[args.index("-filter_complex") + 1]


def test_texts_explain_order_loop_and_limits():
    assert "музыка" in bot_module.MIX_ABILITY and "зацикл" in bot_module.MIX_ABILITY
    assert "не режет" in bot_module.MIX_ABILITY and "пока нет" in bot_module.MIX_ABILITY
    assert "сначала пришлите музыку" in bot_module.MIX_HELP


def test_extract_accepts_audio_video_and_media_documents_only():
    assert extract({"voice": {"file_id": "v", "file_size": 5}}) == ("v", 5)
    assert extract({"video_note": {"file_id": "n"}}) == ("n", None)
    assert extract({"document": {"file_id": "d", "mime_type": "audio/mpeg"}}) == (
        "d",
        None,
    )
    assert (
        extract({"document": {"file_id": "d", "mime_type": "application/pdf"}}) is None
    )
    assert extract({"photo": [{"file_id": "p"}]}) is None
    assert extract({"audio": {"file_id": 5}}) is None


class MediaApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.sent, self.fail_download = [], None

    def download(self, file_id, dest, limit, **kw):
        if self.fail_download:
            raise self.fail_download
        Path(dest).write_bytes(b"data")

    def send_audio(self, chat_id, path, title, **kw):
        self.sent.append((chat_id, Path(path).read_bytes(), title))


def fake_mixer(mode, a, b, out):
    Path(out).write_bytes(b"mp3:" + mode.encode())
    return 24.0


def wait_idle(service, user=101):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with service.lock:
            if user not in service.busy and service.jobs.empty():
                return
        time.sleep(0.01)
    raise AssertionError("worker did not finish")


@pytest.fixture
def service(tmp_path):
    api = MediaApi()
    svc = MixService(api, tmp_path / "mix", mixer=fake_mixer)
    svc.start()
    yield SimpleNamespace(svc=svc, api=api, dir=tmp_path / "mix")
    svc.shutdown()


def texts(api):
    return [f["text"] for m, f in api.calls if m == "sendMessage"]


def test_two_files_then_mode_sends_audio_and_removes_everything(service):
    svc, api = service.svc, service.api
    assert svc.accept(101, 101, "f1", 1000) == "ok"
    wait_idle(svc)
    assert "Первый трек" in texts(api)[-1]
    assert svc.choose(101, 101, "concat") == "none"  # only one file yet
    assert svc.accept(101, 101, "f2", 1000) == "ok"
    wait_idle(svc)
    keyboard = [f for m, f in api.calls if m == "sendMessage"][-1]["reply_markup"]
    data = [b["callback_data"] for b in keyboard["inline_keyboard"][0]]
    assert data == ["sb:mix:101:concat", "sb:mix:101:overlay"]
    assert svc.choose(101, 101, "overlay") == "ok"
    wait_idle(svc)
    assert api.sent == [(101, b"mp3:overlay", "Микс от Собра")]
    assert list(service.dir.iterdir()) == []
    assert svc.choose(101, 101, "overlay") == "none"  # already consumed


def test_oversized_file_is_refused_before_download(service):
    assert service.svc.accept(101, 101, "f", MAX_FILE + 1) == "toobig"
    assert service.svc.jobs.empty()


def test_download_failure_cleans_up_and_tells_the_person(service):
    service.api.fail_download = FileTooBig()
    service.svc.accept(101, 101, "f", None)
    wait_idle(service.svc)
    assert "20 МБ" in texts(service.api)[-1]
    assert list(service.dir.iterdir()) == []
    service.api.fail_download = NetworkError("x")
    service.svc.accept(101, 101, "f", None)
    wait_idle(service.svc)
    assert "Не удалось получить" in texts(service.api)[-1]
    assert list(service.dir.iterdir()) == []


def test_mix_error_is_reported_and_files_removed(tmp_path):
    api = MediaApi()

    def failing(mode, a, b, out):
        raise MixError("Не нашёл в файле звук.")

    svc = MixService(api, tmp_path / "mix", mixer=failing)
    svc.start()
    for name in ("a", "b"):
        svc.accept(101, 101, name, 10)
        wait_idle(svc)
    svc.choose(101, 101, "concat")
    wait_idle(svc)
    assert "Не нашёл" in texts(api)[-1] and api.sent == []
    assert list(Path(tmp_path / "mix").iterdir()) == []
    svc.shutdown()


def test_send_failure_still_removes_files(tmp_path):
    api = MediaApi()
    api.send_audio = lambda *a, **k: (_ for _ in ()).throw(ApiError(500))
    svc = MixService(api, tmp_path / "mix", mixer=fake_mixer)
    svc.start()
    for name in ("a", "b"):
        svc.accept(101, 101, name, 10)
        wait_idle(svc)
    svc.choose(101, 101, "concat")
    wait_idle(svc)
    assert "Не удалось отправить" in texts(api)[-1]
    assert list(Path(tmp_path / "mix").iterdir()) == []
    svc.shutdown()


def test_waiting_pair_expires_and_startup_sweeps_leftovers(tmp_path):
    now = [0.0]
    api = MediaApi()
    svc = MixService(api, tmp_path / "mix", mixer=fake_mixer, clock=lambda: now[0])
    (tmp_path / "mix").mkdir()
    (tmp_path / "mix" / "mix-old").mkdir()
    (tmp_path / "mix" / "mix-old" / "x").write_bytes(b"1")
    svc.start()
    assert list((tmp_path / "mix").iterdir()) == []
    svc.accept(101, 101, "a", 1)
    wait_idle(svc)
    assert len(list((tmp_path / "mix").iterdir())) == 1
    now[0] = 10_000
    svc._expire()
    assert list((tmp_path / "mix").iterdir()) == []
    svc.shutdown()


def test_one_task_per_user_at_a_time(tmp_path):
    gate = threading.Event()
    api = MediaApi()
    original = api.download
    api.download = lambda *a, **k: (gate.wait(2), original(*a, **k))
    svc = MixService(api, tmp_path / "mix", mixer=fake_mixer)
    svc.start()
    assert svc.accept(101, 101, "a", 1) == "ok"
    assert svc.accept(101, 101, "b", 1) == "busy"
    gate.set()
    wait_idle(svc)
    svc.shutdown()


@pytest.fixture
def app(tmp_path):
    store = Store(tmp_path / "t.sqlite3")
    settings = Settings(
        "0:fake",
        (Subject(101, "alice_test"),),
        (Binding(101, -100, 7),),
    )
    api = FakeApi()
    queued = []

    class Mixer:
        def accept(self, *args):
            queued.append(args)
            return "ok"

        def choose(self, *args):
            queued.append(("choose",) + args)
            return "ok"

    yield SimpleNamespace(
        bot=Bot(settings, store, api, "tracker_bot", lambda: MONDAY, mixer=Mixer()),
        api=api,
        queued=queued,
    )
    store.close()


def test_private_subject_media_goes_to_mixer_others_are_ignored(app):
    def media(actor, chat, **extra):
        return {
            "update_id": actor + chat,
            "message": message(actor, chat, text=None) | extra,
        }

    app.bot.handle(media(101, 101, voice={"file_id": "v", "file_size": 9}))
    assert app.queued == [(101, 101, "v", 9)]
    app.bot.handle(media(101, -100, voice={"file_id": "g"}))  # group
    app.bot.handle(media(303, 303, voice={"file_id": "x"}))  # stranger
    assert len(app.queued) == 1


def test_mix_button_only_for_its_owner(app):
    def press(actor, data):
        app.bot.handle(
            {
                "update_id": 7,
                "callback_query": {
                    "id": "1",
                    "from": {"id": actor},
                    "data": data,
                    "message": message(actor, actor),
                },
            }
        )

    press(101, "sb:mix:101:overlay")
    assert app.queued == [("choose", 101, 101, "overlay")]
    press(101, "sb:mix:202:overlay")
    assert len(app.queued) == 1


@pytest.mark.skipif(not HAVE_FFMPEG, reason="нет ffmpeg или ffprobe")
@pytest.mark.parametrize("mode", ["concat", "overlay"])
def test_real_ffmpeg_run_on_generated_files(tmp_path, mode):
    def tone(name, freq, seconds):
        path = tmp_path / name
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:duration={seconds}",
                str(path),
            ],
            check=True,
            timeout=60,
        )
        return path

    a, b = tone("a.wav", 440, 20), tone("b.wav", 660, 20)
    out = tmp_path / "out.mp3"
    seconds = make_mix(mode, a, b, out)
    assert 15 <= seconds <= 30 and out.stat().st_size > 1000
    assert abs(mixer.probe(out) - seconds) < 1.5


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")
def test_real_ffmpeg_loops_a_short_second_track_over_the_music(tmp_path):
    def tone(name, freq, seconds):
        path = tmp_path / name
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"]
            + [f"sine=frequency={freq}:duration={seconds}", str(path)],
            check=True,
            timeout=60,
        )
        return path

    out = tmp_path / "out.mp3"
    seconds = make_mix("overlay", tone("a.wav", 220, 35), tone("b.wav", 880, 4), out)
    assert seconds == 30.0 and abs(mixer.probe(out) - 30.0) < 1.5


def test_unwritable_workdir_turns_mixes_off_without_failing(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_bytes(b"x")  # a file in place of the parent: mkdir cannot work
    svc = MixService(MediaApi(), blocker / "mix", mixer=fake_mixer)
    assert svc.start() is False and svc.thread is None
    assert svc.accept(101, 101, "f", 1) == "off"
    assert svc.choose(101, 101, "concat") == "off"
    svc.shutdown()


def test_bot_answers_when_mixes_are_off(app):
    app.bot.mixer.accept = lambda *a: "off"
    app.bot.handle(
        {"update_id": 1, "message": message(text=None, voice={"file_id": "v"})}
    )
    sent = [f for m, f in app.api.calls if m == "sendMessage"]
    assert "недоступны" in sent[-1]["text"]


def test_start_removes_only_its_own_mix_dirs(tmp_path):
    work = tmp_path / "shared"
    work.mkdir()
    (work / "mix-crashed").mkdir()
    (work / "mix-crashed" / "in0.bin").write_bytes(b"1")
    (work / "sobriety.sqlite3").write_bytes(b"db")
    (work / "notes").mkdir()
    (work / "mix-file").write_bytes(b"not a dir")
    svc = MixService(MediaApi(), work, mixer=fake_mixer)
    assert svc.start() is True
    names = sorted(p.name for p in work.iterdir())
    assert names == ["mix-file", "notes", "sobriety.sqlite3"]
    svc.shutdown()


def test_inputs_are_restricted_to_plain_media_formats():
    args, _ = build("concat", Path("a"), Path("b"), Path("o.mp3"), 100, 100)
    assert args.count("-format_whitelist") == 2
    assert args[args.index("-format_whitelist") + 1] == FORMATS
    for banned in ("hls", "concat", "image2", "data"):
        assert banned not in FORMATS.split(",")
    assert args.count("-protocol_whitelist") == 2


def test_ffmpeg_runs_with_an_address_space_limit(monkeypatch):
    seen = []
    info = b'{"streams":[{}],"format":{"duration":"40"}}'

    def fake_run(args, **kwargs):
        seen.append((args[0], kwargs.get("preexec_fn")))
        return SimpleNamespace(returncode=0, stdout=info)

    monkeypatch.setattr(mixer.subprocess, "run", fake_run)
    make_mix("concat", Path("a"), Path("b"), Path("o.mp3"))
    assert [name for name, _ in seen] == ["ffprobe", "ffprobe", "ffmpeg"]
    assert all(fn is mixer.limit_memory for _, fn in seen)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="нет ffmpeg или ffprobe")
def test_real_ffmpeg_refuses_playlists_and_concat_scripts_but_reads_media(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("не должно читаться")
    playlist = tmp_path / "p.m3u8"
    playlist.write_text(
        f"#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXTINF:3,\n{secret}\n#EXT-X-ENDLIST\n"
    )
    script = tmp_path / "c.txt"
    script.write_text(f"ffconcat version 1.0\nfile '{secret}'\n")
    for bad in (playlist, script):
        with pytest.raises(MixError):
            mixer.probe(bad)

    def make(name, *extra):
        path = tmp_path / name
        cmd = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=3"]
        subprocess.run([*cmd, *extra, str(path)], check=True, timeout=60)
        return path

    opus = ("-c:a", "libopus")
    for good in (
        make("a.mp3"),
        make("a.wav"),
        make("a.flac"),
        make("a.m4a"),
        make("a.ogg", *opus),
        make("a.webm", *opus),
    ):
        assert 2 < mixer.probe(good) < 4


def mix_app(tmp_path, enabled=True):
    store = Store(tmp_path / "h.sqlite3")
    settings = Settings(
        "0:fake", (Subject(101, "alice_test"),), (Binding(101, -100, 7),)
    )
    api, submitted = FakeApi(), []

    class Chat:
        def submit(self, user_id, chat_id, text, history, abilities=""):
            submitted.append(abilities)
            return "ok"

        def drain(self):
            return []

    mixer_stub = SimpleNamespace(enabled=enabled)
    bot = Bot(
        settings,
        store,
        api,
        "tracker_bot",
        lambda: MONDAY,
        chat=Chat(),
        mixer=mixer_stub,
    )
    return SimpleNamespace(bot=bot, api=api, submitted=submitted, store=store)


@pytest.mark.parametrize(
    "enabled,actor,chat,mentioned",
    [
        (True, 101, 101, True),
        (False, 101, 101, False),  # mixer.start() gave False
        (True, 303, 303, False),  # not a subject: no model at all
    ],
)
def test_model_is_told_about_mixes_only_where_they_work(
    tmp_path, enabled, actor, chat, mentioned
):
    app = mix_app(tmp_path, enabled)
    app.bot.handle(
        {"update_id": 1, "message": message(actor, chat, text="Умеешь миксы?")}
    )
    if actor == 101:
        assert app.submitted == [bot_module.MIX_ABILITY if mentioned else ""]
    else:
        assert app.submitted == []
    app.store.close()


def test_abilities_are_appended_to_a_custom_system_text():
    from sobriety.llm import ChatService, LLMConfig

    class NoJobs(ChatService):
        def _tools_on(self):
            return False

    config = LLMConfig("https://r.test/v1", "k", "m", system="Свой текст.")
    chat = NoJobs(config, "0:fake", api=FakeApi())
    chat.submit(101, 101, "привет", [], bot_module.MIX_ABILITY)
    system = chat.jobs.get_nowait().messages[0]["content"]
    assert system.startswith("Свой текст.") and "два файла" in system


def test_help_mentions_mixes_only_when_enabled(tmp_path):
    for enabled in (True, False):
        app = mix_app(tmp_path / str(enabled), enabled)
        app.bot.handle({"update_id": 1, "message": message(text="/help")})
        said = [f["text"] for m, f in app.api.calls if m == "sendMessage"][-1]
        assert ("Миксы" in said) is enabled
        app.store.close()


def test_stranger_gets_no_help(tmp_path):
    app = mix_app(tmp_path)
    app.bot.handle({"update_id": 1, "message": message(303, 303, text="/help")})
    assert not [1 for m, f in app.api.calls if m == "sendMessage"]
    app.store.close()


def test_first_file_hint_says_what_comes_next(service):
    service.svc.accept(101, 101, "f1", 1000)
    wait_idle(service.svc)
    said = texts(service.api)
    assert len(said) == 1 and "второй" in said[0] and "склейку или наложение" in said[0]
    assert "первым должна быть музыка" in said[0]


@pytest.mark.parametrize("tools_on", [True, False])
def test_system_text_is_system_then_abilities_then_hint(tools_on):
    from sobriety.llm import ChatService, LLMConfig
    from sobriety.tools import HINT

    class Chat(ChatService):
        def _tools_on(self):
            return tools_on

    config = LLMConfig("https://r.test/v1", "k", "m", system="Свой текст.")
    chat = Chat(config, "0:fake", api=FakeApi())
    chat.submit(101, 101, "привет", [], bot_module.MIX_ABILITY)
    system = chat.jobs.get_nowait().messages[0]["content"]
    expected = "Свой текст." + bot_module.MIX_ABILITY + (HINT if tools_on else "")
    assert system == expected


def test_help_is_in_the_menu_only_when_chat_or_working_mixer(tmp_path):
    def menu(chat, mixer):
        store = Store(tmp_path / f"m{bool(chat)}{getattr(mixer, 'enabled', None)}.db")
        settings = Settings("0:fake", (Subject(101, "alice_test"),), ())
        bot = Bot(
            settings,
            store,
            FakeApi(),
            "tracker_bot",
            lambda: MONDAY,
            chat=chat,
            mixer=mixer,
        )
        names = [c["command"] for c in bot.commands(ai=True)]
        store.close()
        return names

    off, on = SimpleNamespace(enabled=False), SimpleNamespace(enabled=True)
    assert "help" not in menu(None, off)
    assert "help" not in menu(None, None)
    assert "help" in menu(None, on)
    assert "help" in menu(object(), off)


def test_help_gives_nothing_in_a_group_or_to_a_gift_guest(tmp_path):
    app = mix_app(tmp_path)
    app.bot.handle(
        {"update_id": 1, "message": message(101, -100, thread=7, text="/help")}
    )
    app.store.close()
    assert not [1 for m, f in app.api.calls if m == "sendMessage"]


def test_gift_guest_help_is_silent_and_opens_nothing(tmp_path):
    app = mix_app(tmp_path)
    expires = MONDAY.timestamp() + 3600
    invite = {"actor": 303, "expires": expires, "uid": 101, "chat": -100, "thread": 7}
    app.store.db.execute(
        "INSERT INTO meta VALUES (?, ?)", ("gift_invite:tok", json.dumps(invite))
    )
    app.store.activate_gift("tok", 303, MONDAY)
    app.bot.handle({"update_id": 2, "message": message(303, 303, text="/help")})
    sent = [f["text"] for m, f in app.api.calls if m == "sendMessage"]
    access = app.store.gift_access(303, MONDAY)
    app.store.close()
    assert sent == [] and access  # nothing said, nothing opened, access untouched
    assert not [1 for m, f in app.api.calls if m == "setMyCommands"]
