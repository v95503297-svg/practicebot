import pytest
from pydantic import ValidationError

from appointment_bot import config


def _heartbeat_settings(field, value):
    values = config.settings.model_dump()
    values.update(EXTERNAL_HEARTBEAT_URL=None, EXTERNAL_HEARTBEAT_FAILURE_URL=None)
    values[field] = value
    return config.Settings(_env_file=None, **values)


@pytest.mark.parametrize("value", [[], [2001], [2001, 2002], [2001, 2001]])
def test_statistics_exclusions_accept_explicit_id_lists(value):
    assert _heartbeat_settings("STATISTICS_EXCLUDED_CHAT_IDS", value).STATISTICS_EXCLUDED_CHAT_IDS == value


@pytest.mark.parametrize("value", [[True], [False], [0], [-2001], ["2001"], [1.5],
                                  [None], [2**63], list(range(1, 102))])
def test_statistics_exclusions_reject_ambiguous_or_unbounded_ids(value):
    with pytest.raises(ValidationError):
        _heartbeat_settings("STATISTICS_EXCLUDED_CHAT_IDS", value)


@pytest.mark.parametrize("value,expected", [(60, 60), (300, 300), ("300.0", 300)])
def test_monitoring_interval_fits_health_and_heartbeat_windows(value, expected):
    assert _heartbeat_settings("MONITORING_INTERVAL_SECONDS", value).MONITORING_INTERVAL_SECONDS == expected


@pytest.mark.parametrize("value", [59, 301, 600, 1200, 86400])
def test_monitoring_interval_rejects_slow_checks_before_startup(value):
    with pytest.raises(ValidationError):
        _heartbeat_settings("MONITORING_INTERVAL_SECONDS", value)


@pytest.mark.parametrize("field", ["EXTERNAL_HEARTBEAT_URL", "EXTERNAL_HEARTBEAT_FAILURE_URL"])
@pytest.mark.parametrize("value, expected", [
    (None, None), (" \r\n\t", None),
    ("  https://monitor.example/ping/secret\r\n", "https://monitor.example/ping/secret"),
    ("http://localhost:8080/ping?key=secret", "http://localhost:8080/ping?key=secret"),
])
def test_heartbeat_endpoints_accept_valid_urls_and_trim_outer_whitespace(field, value, expected):
    assert getattr(_heartbeat_settings(field, value), field) == expected


@pytest.mark.parametrize("field", ["EXTERNAL_HEARTBEAT_URL", "EXTERNAL_HEARTBEAT_FAILURE_URL"])
@pytest.mark.parametrize("value", [
    "https://monitor.example/secret\r/fail", "https://monitor.example/se\ncret/fail",
    "https://monitor.example/se\tcret", "https://monitor.example/se\x00cret",
    "https://monitor.example/se cret", "https://monitor.example/secret#fragment",
    "ftp://monitor.example/secret", "https:///secret", "secret", "https://[broken/secret",
    "https://monitor.example:65536/secret", "https://user:password@monitor.example/secret",
])
def test_heartbeat_endpoints_reject_bad_configuration_without_disclosing_secret(field, value):
    with pytest.raises(ValidationError) as caught:
        _heartbeat_settings(field, value)
    assert field in str(caught.value)
    assert "secret" not in str(caught.value)
    assert "password@" not in str(caught.value)


def test_runtime_configuration_requires_service_account_file(mocker, tmp_path):
    missing_path = tmp_path / "missing-service-account.json"
    mocker.patch.object(config, "SERVICE_ACCOUNT_FILE_PATH", missing_path)

    with pytest.raises(EnvironmentError, match="не найден"):
        config.validate_runtime_configuration()


def test_runtime_configuration_accepts_existing_service_account_file(mocker, tmp_path):
    service_account_path = tmp_path / "service-account.json"
    service_account_path.write_text("{}", encoding="utf-8")
    mocker.patch.object(config, "SERVICE_ACCOUNT_FILE_PATH", service_account_path)

    config.validate_runtime_configuration()


def test_remote_backup_requires_destination_when_enabled(mocker, tmp_path):
    service_account_path = tmp_path / "service-account.json"
    service_account_path.write_text("{}", encoding="utf-8")
    mocker.patch.object(config, "SERVICE_ACCOUNT_FILE_PATH", service_account_path)
    mocker.patch.object(config.settings, "BACKUP_ENABLED", True)
    mocker.patch.object(config.settings, "BACKUP_REMOTE_ENABLED", True)
    mocker.patch.object(config.settings, "BACKUP_REMOTE_DESTINATION", None)

    with pytest.raises(EnvironmentError, match="BACKUP_REMOTE_DESTINATION"):
        config.validate_runtime_configuration()


def test_remote_backup_requires_local_backups_when_enabled(mocker, tmp_path):
    service_account_path = tmp_path / "service-account.json"
    service_account_path.write_text("{}", encoding="utf-8")
    mocker.patch.object(config, "SERVICE_ACCOUNT_FILE_PATH", service_account_path)
    mocker.patch.object(config.settings, "BACKUP_ENABLED", False)
    mocker.patch.object(config.settings, "BACKUP_REMOTE_ENABLED", True)

    with pytest.raises(EnvironmentError, match="BACKUP_ENABLED"):
        config.validate_runtime_configuration()


def test_runtime_configuration_accepts_complete_remote_backup_setup(
        mocker,
        tmp_path,
):
    service_account_path = tmp_path / "service-account.json"
    service_account_path.write_text("{}", encoding="utf-8")
    rclone_config_path = tmp_path / "rclone.conf"
    rclone_config_path.write_text("[archive]\ntype = local\n", encoding="utf-8")
    mocker.patch.object(config, "SERVICE_ACCOUNT_FILE_PATH", service_account_path)
    mocker.patch.object(config, "RCLONE_CONFIG_FILE_PATH", rclone_config_path)
    mocker.patch.object(config.settings, "BACKUP_ENABLED", True)
    mocker.patch.object(config.settings, "BACKUP_REMOTE_ENABLED", True)
    mocker.patch.object(
        config.settings,
        "BACKUP_REMOTE_DESTINATION",
        "archive:appointment-bot",
    )
    mocker.patch.object(config.shutil, "which", return_value="/usr/bin/rclone")

    config.validate_runtime_configuration()
