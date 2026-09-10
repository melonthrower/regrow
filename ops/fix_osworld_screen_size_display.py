"""Close the per-request X11 connection in the OSWorld guest screen-size route."""
from pathlib import Path
import argparse


OLD = '''        d = display.Display()
        screen_width = d.screen().width_in_pixels
        screen_height = d.screen().height_in_pixels'''
NEW = '''        d = display.Display()
        try:
            screen_width = d.screen().width_in_pixels
            screen_height = d.screen().height_in_pixels
        finally:
            d.close()'''


def patch_source(source: str) -> str:
    if NEW in source:
        return source
    if source.count(OLD) != 1:
        raise ValueError('Expected exactly one unpatched Linux screen-size block')
    return source.replace(OLD, NEW, 1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('server_source', type=Path)
    path = parser.parse_args().server_source
    original = path.read_bytes()
    source = original.decode('utf-8')
    patched = patch_source(source)
    if patched == source:
        print('already patched')
    else:
        backup = path.with_name(path.name + '.before-screen-size-close')
        with backup.open('xb') as stream:
            stream.write(original)
        compile(patched, str(path), 'exec')
        path.write_text(patched, encoding='utf-8')
        print('patched; original saved to', backup)
