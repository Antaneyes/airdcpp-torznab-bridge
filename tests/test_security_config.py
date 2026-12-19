import pytest
from pydantic import SecretStr

from app.config import Settings
from app.core.security import valid_login


def test_runtime_validation_and_login(tmp_path):
    with pytest.raises(ValueError, match="AIRDCPP_USER"):
        Settings(data_dir=tmp_path).validate_runtime()
    settings = Settings(
        data_dir=tmp_path,
        airdcpp_user="air",
        airdcpp_pass=SecretStr("pass"),
        bridge_api_key=SecretStr("api"),
        bridge_username="arr",
        bridge_password=SecretStr("secret"),
    )
    settings.validate_runtime()
    assert valid_login("arr", "secret", settings)
    assert not valid_login("arr", "wrong", settings)
    assert Settings(allow_insecure=True, airdcpp_user="air", airdcpp_pass=SecretStr("pass")).allow_insecure


def test_timeout_and_season_inspect_settings_bounds():
    defaults = Settings(testing=True)
    assert defaults.download_search_timeout == 30.0
    assert defaults.season_inspect_concurrency == 3

    high = Settings(
        testing=True,
        download_search_timeout=120.0,
        season_inspect_max=200,
        season_inspect_timeout=120.0,
        season_inspect_concurrency=16,
    )
    assert high.download_search_timeout == 120.0
    assert high.season_inspect_max == 200
    assert high.season_inspect_timeout == 120.0
    assert high.season_inspect_concurrency == 16
