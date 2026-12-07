"""Tests for dia.sources.access: narrowed, refreshing credentials for reading a source."""

import datetime as dt
import json

import pytest

from dia.sources.access import build_read_only_policy, narrowed_session, reader_client
from dia.sources.models import ResolvedLocation

ROLE = "arn:aws:iam::111111111111:role/read-role"
BUCKET = "source-bucket"
LOCATION = ResolvedLocation(bucket=BUCKET, prefix="files/", cross_account=True, ours=False)


class FakeSts:
    """Hands out numbered credentials, each expiring a given time after it was issued."""

    def __init__(self, lifetimes):
        self.lifetimes = list(lifetimes)
        self.calls = []

    def assume_role(self, **kwargs):
        self.calls.append(kwargs)
        number = len(self.calls)
        lifetime = self.lifetimes[min(number, len(self.lifetimes)) - 1]
        return {
            "Credentials": {
                "AccessKeyId": f"key-{number}",
                "SecretAccessKey": f"secret-{number}",
                "SessionToken": f"token-{number}",
                "Expiration": dt.datetime.now(dt.UTC) + lifetime,
            }
        }


def _frozen(session):
    return session.get_credentials().get_frozen_credentials()


# --- the session policy ---


def test_the_policy_allows_only_get_object_and_list_bucket_on_the_prefix():
    policy = build_read_only_policy(BUCKET, "files/")

    get_object, list_bucket = policy["Statement"]
    assert (get_object["Action"], get_object["Resource"]) == ("s3:GetObject", f"arn:aws:s3:::{BUCKET}/files/*")
    assert (list_bucket["Action"], list_bucket["Resource"]) == ("s3:ListBucket", f"arn:aws:s3:::{BUCKET}")
    assert list_bucket["Condition"] == {"StringLike": {"s3:prefix": "files/*"}}
    assert all(statement["Effect"] == "Allow" for statement in policy["Statement"])


def test_a_bucket_read_whole_has_no_prefix_in_its_policy():
    get_object, list_bucket = build_read_only_policy(BUCKET, "")["Statement"]

    assert get_object["Resource"] == f"arn:aws:s3:::{BUCKET}/*"
    assert list_bucket["Condition"] == {"StringLike": {"s3:prefix": "*"}}


def test_the_policy_fits_in_the_2048_characters_aws_allows_for_a_session_policy():
    longest_bucket = "b" * 63

    assert len(json.dumps(build_read_only_policy(longest_bucket, "p" * 200 + "/"))) < 2048


# --- the session ---


def test_the_role_is_assumed_with_the_session_policy_and_a_session_name():
    sts = FakeSts([dt.timedelta(hours=1)])

    narrowed_session(ROLE, sts, LOCATION, "dia-text")

    (call,) = sts.calls
    assert call["RoleArn"] == ROLE
    assert call["RoleSessionName"] == "dia-text"
    assert json.loads(call["Policy"]) == build_read_only_policy(BUCKET, "files/")


def test_the_session_uses_the_assumed_credentials():
    session = narrowed_session(ROLE, FakeSts([dt.timedelta(hours=1)]), LOCATION, "dia-text")

    frozen = _frozen(session)
    assert (frozen.access_key, frozen.secret_key, frozen.token) == ("key-1", "secret-1", "token-1")


def test_credentials_with_plenty_of_time_left_are_not_fetched_again():
    sts = FakeSts([dt.timedelta(hours=1)])
    session = narrowed_session(ROLE, sts, LOCATION, "dia-text")

    for _ in range(5):
        _frozen(session)

    assert len(sts.calls) == 1


def test_credentials_close_to_expiry_are_fetched_again_with_the_same_policy():
    sts = FakeSts([dt.timedelta(minutes=2), dt.timedelta(hours=1)])
    session = narrowed_session(ROLE, sts, LOCATION, "dia-text")

    frozen = _frozen(session)

    assert frozen.access_key == "key-2"
    assert len(sts.calls) == 2
    assert sts.calls[1]["Policy"] == sts.calls[0]["Policy"]
    assert sts.calls[1]["RoleArn"] == ROLE


# --- the client ---


def test_a_cross_account_location_without_a_role_is_refused():
    with pytest.raises(ValueError, match="cross-account role"):
        reader_client(LOCATION, None, FakeSts([]), session_name="dia-text")


def test_a_cross_account_client_reads_with_the_assumed_credentials():
    sts = FakeSts([dt.timedelta(hours=1)])

    client = reader_client(LOCATION, ROLE, sts, session_name="dia-text")

    assert len(sts.calls) == 1
    assert client.meta.region_name == "eu-west-2"


def test_a_direct_location_does_not_assume_a_role(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "own-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "own-secret")
    sts = FakeSts([])
    direct = ResolvedLocation(bucket=BUCKET, prefix="files/", cross_account=False, ours=False)

    client = reader_client(direct, ROLE, sts, session_name="dia-text")

    assert sts.calls == []
    assert client.meta.region_name == "eu-west-2"
