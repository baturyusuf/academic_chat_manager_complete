import asyncio
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from telethon.errors import ReactionInvalidError

from academic_chat_manager import main
from academic_chat_manager.storage import Store


def chat(peer_id, title):
    return dict(peer_id=peer_id, title=title, access_hash=None, kind="Grup", username=None,
                can_send=1, unread_count=0, last_message="", last_message_at=None)


def message(mid, **extra):
    return dict(peer_id=-5, message_id=mid, sender_id=None, sender_name="Ayşe",
                text=f"Mesaj {mid}", date=None, outgoing=0, media_json=None, **extra)


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(main.security, "get_secret", lambda _: None)
    monkeypatch.setattr(main.MainWindow, "_updates_enabled", lambda self: False)
    preferences = QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat)
    preferences.setValue("onboarding/dismissed", True)
    window = main.MainWindow(Store(tmp_path / "chat.sqlite3"), preferences=preferences)
    yield window
    window._dialog_sync_timer.stop()
    window.telegram = None
    window.close()


async def test_update_check_shows_failure_and_can_be_retried(window, monkeypatch):
    import ssl
    from urllib.error import URLError
    from academic_chat_manager import update_view

    monkeypatch.setattr(window, "_updates_enabled", lambda: True)

    def fail_check(*args):
        raise URLError(ssl.SSLCertVerificationError("untrusted certificate"))

    monkeypatch.setattr(update_view.update_service, "check_update", fail_check)
    await window._check_updates(manual=True)

    assert "Tekrar dene" in window.update_button.text()
    assert "TLS sertifikası" in window.update_button.toolTip()
    assert "TLS sertifikası" in window.statusBar().currentMessage()
    assert window.update_button.isEnabled()
    assert window._update is None

    verified_update = update_view.update_service.Update("0.1.42", 12, "0" * 64, b"verified")
    monkeypatch.setattr(update_view.update_service, "check_update", lambda *args: verified_update)
    await window._check_updates(manual=True)

    assert window.update_button.text() == "↑ Güncelleme: v0.1.42"
    assert window._update is verified_update
    assert window.update_button.isEnabled()


def test_folder_badges_count_only_direct_children(window):
    store = window.store
    root = store.create_collection("RUDIC")
    license_folder = store.create_collection("Lisans", root)
    store.create_collection("Lisansüstü", root)
    store.create_collection("Mezun", root)
    department = store.create_collection("Bilgisayar Mühendisliği", license_folder)
    store.create_collection("Bilgisayar Bilimleri", license_folder)
    store.create_collection("Yapay Zekâ", license_folder)
    store.create_collection("Yapay Zekâ (İngilizce)", license_folder)
    store.create_collection("Alt klasör", department)
    store.upsert_chats([chat(-5, "Hazırlık grubu"), {**chat(6, "Ayşe"), "kind": "Kişi"}])
    store.add_chats_to_collection(department, [-5, 6])
    window.refresh_tree()

    assert window._tree_items[root].text(0) == "RUDIC (3)"
    assert window._tree_items[license_folder].text(0) == "Lisans (4)"
    assert window._tree_items[department].text(0) == "Bilgisayar Mühendisliği (3)"

    window.collection_search.setText("Hazırlık grubu")
    assert window._tree_items[license_folder].childCount() == 1
    assert window._tree_items[license_folder].text(0) == "Lisans (4)"
    assert window._tree_items[department].text(0) == "Bilgisayar Mühendisliği (3)"

    window.collection_search.clear()
    window._set_hidden_ids([6], True)
    assert window._tree_items[department].text(0) == "Bilgisayar Mühendisliği (2)"
    window._set_hidden_ids([6], False)
    assert window._tree_items[department].text(0) == "Bilgisayar Mühendisliği (3)"


async def test_clicking_quote_loads_missing_history_and_returns_to_recent_messages(window):
    window.store.upsert_chats([chat(-5, "Grup")])
    window.selected_peer = -5
    window.context_mode = "chat"
    quote = message(205, reply_to_message_id=10)
    window._add_reply_metadata(-5, [quote])
    window.store.cache_messages([message(i) for i in range(105, 205)] + [quote])

    async def history_around(peer, mid):
        assert (peer, mid) == (-5, 10)
        return [message(i) for i in range(1, 25)]

    window.telegram = SimpleNamespace(
        client=SimpleNamespace(is_connected=lambda: True), history_around=history_around)
    window.show()
    window._render_messages(-5)
    bubble = window.messages.itemWidget(window.messages.item(window.messages.count() - 1))
    QTest.mouseClick(bubble.reply_quote, Qt.LeftButton)
    await asyncio.sleep(0)
    assert window.messages.currentItem().data(Qt.UserRole)["message_id"] == 10
    assert not window.latest_messages_btn.isHidden()
    window.store.cache_messages([message(206)])
    window._render_messages(-5)
    assert window.messages.currentItem().data(Qt.UserRole)["message_id"] == 10
    window.latest_messages_btn.click()
    assert window.messages.item(window.messages.count() - 1).data(Qt.UserRole)["message_id"] == 206


async def test_legacy_quote_resolves_the_original_message_id(window):
    window.selected_peer = -5
    window.context_mode = "chat"
    window.store.cache_messages([message(10), message(20, reply_json='{"sender":"Ayşe","text":"Merhaba"}')])

    async def reply_target(peer, source):
        assert (peer, source) == (-5, 20)
        return -5, 10

    window.telegram = SimpleNamespace(
        client=SimpleNamespace(is_connected=lambda: True), reply_target=reply_target)
    window._render_messages(-5)
    await window._jump_to_reply(-5, None, 20)
    assert window.messages.currentItem().data(Qt.UserRole)["message_id"] == 10


async def test_sync_refreshes_names_and_new_groups_and_ignores_previous_account(window, monkeypatch):
    rows = [chat(-5, "Eski ad")]
    started, release = asyncio.Event(), asyncio.Event()

    class Service:
        client = SimpleNamespace(is_connected=lambda: True)

        async def connect(self, api_id, api_hash):
            assert (api_id, api_hash) == (123, "stored")
            return {"authorized": True, "user": SimpleNamespace(id=1, first_name="Yusuf")}

        def start_updates(self, *callbacks):
            pass

        async def load_dialogs(self):
            if self.wait:
                started.set()
                await release.wait()
            return list(rows)

        wait = False

    service = Service()
    window._preferences.setValue("telegram/api_id", 123)
    monkeypatch.setattr(main.security, "get_secret", lambda _: "stored")
    monkeypatch.setattr(main, "TelegramService", lambda _: service)
    monkeypatch.setattr(window, "_app_data_dir", lambda: window.store.path.parent)
    await window._reconnect()
    assert window.store.chat(-5)["title"] == "Eski ad"
    assert window._dialog_sync_timer.isActive()
    window.context_mode = "chat"
    window.selected_peer = -5
    rows[:] = [chat(-5, "Yeni ad"), chat(-6, "Yeni grup")]
    await window.sync_chats(background=True)
    assert window.store.chat(-6)["title"] == "Yeni grup"
    assert window.chat_title.text() == "Yeni ad"

    service.wait = True
    rows[:] = [chat(-7, "Önceki hesap")]
    task = asyncio.create_task(window.sync_chats())
    await started.wait()
    window.telegram = None
    release.set()
    await task
    assert window.store.chat(-7) is None


async def test_invalid_reaction_reports_error_without_modal_dialog(window, monkeypatch):
    def fail_if_modal(*args, **kw):
        pytest.fail("The running coroutine must not start a nested dialog loop")

    async def send_reaction(*args):
        await asyncio.sleep(0)
        raise ReactionInvalidError(None)

    monkeypatch.setattr(main.QMessageBox, "warning", fail_if_modal)
    window.telegram = SimpleNamespace(client=SimpleNamespace(is_connected=lambda: True),
                                      send_reaction=send_reaction)
    await window._react_to_message(message(1), "😂")
    assert "😂 tepkisine bu sohbette izin verilmiyor" in window.statusBar().currentMessage()
