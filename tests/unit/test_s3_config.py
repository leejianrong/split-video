import pytest

from split_video.s3_media_store import S3Config


def test_config_reads_the_environment_and_never_shows_the_secret():
    env = {
        "SPLIT_VIDEO_S3_BUCKET": "media",
        "SPLIT_VIDEO_S3_ENDPOINT_URL": "http://s3.internal:9000",
        "SPLIT_VIDEO_S3_PREFIX": "users/u1",
        "SPLIT_VIDEO_S3_ACCESS_KEY_ID": "AKIDEXAMPLE",
        "SPLIT_VIDEO_S3_SECRET_ACCESS_KEY": "do-not-print-me",
    }
    config = S3Config.from_env(env)
    assert (config.bucket, config.endpoint_url, config.prefix, config.path_style) == (
        "media",
        "http://s3.internal:9000",
        "users/u1",
        True,
    )
    assert "do-not-print-me" not in repr(config) and "AKIDEXAMPLE" not in repr(config)


def test_virtual_addressing_and_the_default_credential_chain():
    config = S3Config.from_env({"SPLIT_VIDEO_S3_BUCKET": "b", "SPLIT_VIDEO_S3_ADDRESSING": "virtual"})
    assert not config.path_style and config.access_key_id is None


def test_a_missing_bucket_is_an_error():
    with pytest.raises(RuntimeError, match="SPLIT_VIDEO_S3_BUCKET"):
        S3Config.from_env({})
