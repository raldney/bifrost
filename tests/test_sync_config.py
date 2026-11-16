"""`[sync]` of config.toml: validation of the keys and of the destination schemes."""

import pytest

from bifrost import config
from bifrost.core import BifrostError
from tests.test_config import write


def test_without_sync_table_disables_sync(tmp_path):
    assert config.load(tmp_path).sync is None


def test_interval_and_retention_defaults(tmp_path):
    write(tmp_path, '[sync]\ndestination = "dir:/tmp/x"\n')
    s = config.load(tmp_path).sync
    assert s is not None
    assert (s.destination, s.name, s.interval, s.keep) == ("dir:/tmp/x", None, 60, 30)


def test_accepts_s3_and_dir_with_optional_fields(tmp_path):
    write(
        tmp_path,
        '[sync]\ndestination = "s3://bkt/pre/fixo"\nname = "meu-repo"\ninterval = 0\nkeep = 1\n',
    )
    s = config.load(tmp_path).sync
    assert s is not None
    assert (s.destination, s.name, s.interval, s.keep) == ("s3://bkt/pre/fixo", "meu-repo", 0, 1)


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ('destination = "ftp://x/y"', "sync.destination"),
        ('destination = "dir:relativo"', "sync.destination"),
        ('destination = "s3://"', "sync.destination"),
        ("interval = 5", "sync.destination"),  # no destination
        ('destination = "dir:/x"\ninterval = -1', "sync.interval"),
        ('destination = "dir:/x"\ninterval = true', "sync.interval"),
        ('destination = "dir:/x"\nkeep = 0', "sync.keep"),
        ('destination = "dir:/x"\nname = "../fuga"', "sync.name"),
        ('destination = "dir:/x"\nbanana = 1', "sync.banana"),
    ],
)
def test_invalid_config_names_key_and_file(tmp_path, body, key):
    write(tmp_path, f"[sync]\n{body}\n")
    with pytest.raises(BifrostError) as e:
        config.load(tmp_path)
    assert key in str(e.value) and "config.toml" in str(e.value)
    assert e.value.code == "CONFIG_INVALID"


def test_interval_zero_and_retain_one_are_valid_boundaries(tmp_path):
    write(tmp_path, '[sync]\ndestination = "dir:/x"\ninterval = 0\nkeep = 1\n')
    assert config.load(tmp_path).sync is not None
