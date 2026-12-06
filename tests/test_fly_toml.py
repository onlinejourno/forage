"""fly.toml must parse and carry both settings the deploy depends on.

TOML refuses a table declared twice, and a merge can produce exactly that
(two ``[env]`` blocks) without a textual conflict. Fly would then reject the
config at deploy time, long after the change was reviewed.
"""
import pathlib
import tomllib

FLY = pathlib.Path(__file__).resolve().parent.parent / "fly.toml"


def test_fly_toml_parses_with_one_env_table():
    text = FLY.read_text()
    assert text.count("\n[env]") == 1
    env = tomllib.loads(text)["env"]
    assert env["FORAGE_DB_PATH"] == "/data/forage.db"
    assert env["FORAGE_TRUSTED_CLIENT_IP_HEADER"] == "fly-client-ip"
