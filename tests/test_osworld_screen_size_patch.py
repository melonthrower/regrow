from types import SimpleNamespace

import pytest

from ops.fix_osworld_screen_size_display import OLD, patch_source


SOURCE = 'def get_screen_size():\n    if platform_name == "Linux":\n' + OLD + '''
    return {"width": screen_width, "height": screen_height}
'''


@pytest.mark.parametrize('fails', [False, True])
def test_screen_size_connection_is_closed_on_success_and_failure(fails):
    closed = []

    def screen():
        if fails:
            raise RuntimeError('X11 read failed')
        return SimpleNamespace(width_in_pixels=1280, height_in_pixels=800)

    connection = SimpleNamespace(screen=screen, close=lambda: closed.append(True))
    namespace = {'platform_name': 'Linux', 'display': SimpleNamespace(Display=lambda: connection)}
    exec(patch_source(SOURCE), namespace)
    if fails:
        with pytest.raises(RuntimeError, match='X11 read failed'):
            namespace['get_screen_size']()
    else:
        assert namespace['get_screen_size']() == {'width': 1280, 'height': 800}
    assert closed == [True]


def test_patch_does_not_duplicate_cleanup_or_touch_an_unexpected_server():
    patched = patch_source(SOURCE)
    assert patch_source(patched) == patched
    with pytest.raises(ValueError, match='exactly one'):
        patch_source('def different_route(): pass\n')
