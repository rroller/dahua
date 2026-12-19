"""A device that refuses devVideoInput's instance is asked nothing more.

`get_lighting_schemes` asks `devVideoInput.factory.instance` with
`verify_result=False`, so a refusal comes back as `{"result": false}` rather
than raising. False is an int in Python, and the check was a bare
`isinstance(object_id, int)`, so the refusal was taken for an object and the
client went on to send `getCapsEx` and `destroy`. `request` leaves out a falsy
object, so both went with no object at all: two requests per channel, on every
probe, to a device that had already said no.

Every other instance in this client (PTZ, accessControl, VideoTalkPhone,
mediaFileFind) already refused True, False and anything not above zero. This
is the same test.
"""

import pytest

from custom_components.dahua.rpc2 import DahuaRpc2Client


class _Scripted(DahuaRpc2Client):
    def __init__(self, instance):
        super().__init__("u", "p", "cam", 80, 554, object())
        self._session_id = "sess-1"
        self.sent = []
        self.script = {
            "devVideoInput.factory.instance": instance,
            "devVideoInput.getCapsEx": {
                "params": {
                    "caps": {
                        "LightingMixSolution": {
                            "Support": True,
                            "LightingScheme": ["WhiteMode", "AIMode"],
                        }
                    }
                }
            },
        }

    async def request(self, method, params=None, object_id=None, **kwargs):
        self.sent.append((method, object_id))
        return self.script.get(method, {"result": True})


@pytest.mark.parametrize("result", [False, True, 0, -1, None, "7", 7.0])
async def test_no_object_means_nothing_more_is_asked(result):
    client = _Scripted({"result": result})

    assert await client.get_lighting_schemes(2) is None
    assert client.sent == [("devVideoInput.factory.instance", None)]


@pytest.mark.parametrize("result", [1, 7, 2**31])
async def test_an_object_is_asked_and_destroyed(result):
    """The control: a real id still reads the channel's modes."""
    client = _Scripted({"result": result})

    assert await client.get_lighting_schemes(2) == ["WhiteMode", "AIMode"]
    assert client.sent == [
        ("devVideoInput.factory.instance", None),
        ("devVideoInput.getCapsEx", result),
        ("devVideoInput.destroy", result),
    ]
