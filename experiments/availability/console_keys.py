"""PC AT set-1 events for the temporary Alpine console's US keymap."""

_PLAIN = {}
for _letters, _first in [('1234567890', 2), ('qwertyuiop', 16),
                          ('asdfghjkl', 30), ('zxcvbnm', 44)]:
    _PLAIN.update({letter: _first + index for index, letter in enumerate(_letters)})
_PLAIN.update({'-':12, '=':13, '[':26, ']':27, ';':39, "'":40,
               '`':41, '\\':43, ',':51, '.':52, '/':53, ' ':57, '\n':28})
_SHIFT = dict(zip('!@#$%^&*()_+{}:"~|<>?', '1234567890-=[];\'`\\,./'))


def scan_codes(text):
    events = []
    for character in text:
        shifted = character in _SHIFT or 'A' <= character <= 'Z'
        base = _SHIFT.get(character, character.lower() if 'A' <= character <= 'Z' else character)
        if base not in _PLAIN:
            raise ValueError('Bootstrap accepts printable ASCII and line feed only')
        code = _PLAIN[base]
        if shifted:events.append(42)
        events.extend((code, code + 128))
        if shifted:events.append(170)
    return events


def encode(text):
    return ','.join(map(str, scan_codes(text)))
