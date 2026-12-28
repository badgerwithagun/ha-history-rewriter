import pytest

from fake_home_assistant import FakeHomeAssistant


@pytest.fixture
def home_assistant():
    with FakeHomeAssistant() as fake:
        yield fake
