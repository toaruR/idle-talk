"""AI 自身の機能の一覧 (capabilities)。"""
from idle_talk.capabilities import Capabilities, appliance_words, capability_note


def test_minimal_lists_chat_and_modes_only():
    note = capability_note(Capabilities())
    assert "声で雑談" in note and "文字起こし" in note
    assert "家電" not in note.split("今使えること:")[1].split("この一覧")[0]
    assert "Web" not in note and "画面を一緒に見る" not in note
    assert "やったふり" in note


def test_appliance_words():
    words = appliance_words(("light:on", "light:off", "light:level:100", "light:down", "ac:cool:26.5"))
    assert words == "照明をつける・照明を消す・照明を 100%・照明を一段暗く・冷房 26.5 度"


def test_appliance_available():
    note = capability_note(Capabilities(signals=("light:on", "light:down")))
    assert "家電を赤外線で操作する (登録済み: 照明をつける・照明を一段暗く)" in note
    assert "今は使えないこと:" not in note


def test_appliance_off_in_drama_mode():
    note = capability_note(Capabilities(signals=("light:on",), control_off="ドラマモード"))
    can, off = note.split("今は使えないこと:")
    assert "家電" not in can
    assert "今はドラマモード中なので使えない" in off


def test_full():
    note = capability_note(Capabilities(search=True, realtime=True, page=True, wake=("チャッピー",),
                                        voice_id=True, vision=True, topics=True, weather=True))
    for word in ("Web で調べて", "X (旧 Twitter)", "見ているページ", "「チャッピー」と呼ぶ", "名前で呼ぶ",
                 "画面を一緒に見る", "カメラで見る", "ニュース・天気の話題"):
        assert word in note


def test_director_adds_note_to_normal_response_only(tmp_path):
    from types import SimpleNamespace

    from test_memory import make
    d, _, store, _, _ = make(tmp_path)
    try:
        d.remo = SimpleNamespace(signals={"light:down": {}})
        assert "このアプリ) の機能" not in d._chat_messages()[0]["content"]
        system = d._chat_messages(include_capabilities=True)[0]["content"]
        assert "登録済み: 照明を一段暗く" in system.split("今使えること:")[1].split("この一覧")[0]
        d.drama_on = True
        assert "今はドラマモード中なので使えない" in d._chat_messages(include_capabilities=True)[0]["content"]
    finally:
        d.close()
        store.close()
