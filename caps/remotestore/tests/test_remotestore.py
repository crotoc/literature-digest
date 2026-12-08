
import pytest

from caps.remotestore import InvalidRemotePath, validate_path


@pytest.mark.parametrize("bad", ["/abs", "a/../b", "a\\b"])
def test_bad_paths_are_refused(bad):
    with pytest.raises(InvalidRemotePath):
        validate_path(bad)
