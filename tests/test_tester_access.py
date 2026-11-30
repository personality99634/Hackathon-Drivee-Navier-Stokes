"""A fresh installation can inspect or stop external access without credentials."""

from unittest.mock import Mock

import pytest

from driver_demand import tester_access


@pytest.mark.parametrize("action", [tester_access.show, tester_access.stop])
def test_fresh_installation_status_and_stop_do_not_read_secrets_or_contact_service(
    tmp_path, monkeypatch, capsys, action
):
    folder = tmp_path / ".tools" / "tester-access"
    monkeypatch.setattr(tester_access, "FOLDER", folder)
    read = Mock(side_effect=AssertionError("No config exists"))
    contact = Mock(side_effect=AssertionError("No service should be contacted"))
    monkeypatch.setattr(tester_access, "read_config", read)
    monkeypatch.setattr(tester_access, "local_control", contact)
    action()
    assert "выключен" in capsys.readouterr().out
    read.assert_not_called()
    contact.assert_not_called()
    assert not folder.exists()
