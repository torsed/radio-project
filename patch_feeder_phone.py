from pathlib import Path
import shutil

src = '/usr/local/sbin/radio-stream-feeder.py'
dst = '/home/hermes/share/radio-project-bundle/staging/radio-stream-feeder.py'
shutil.copyfile(src, dst)

p = Path(dst)
s = p.read_text()

old = '''def source_flags(url):
    """Только для YouTube: proxy, cookies-совместимые и POT-аргументы."""
    if not is_youtube_url(url):
        return []
    return [
        "--proxy", "socks5://172.17.0.1:40000",
        "--impersonate", "firefox",
        "--js-runtimes", "deno:/opt/deno/deno",
        "--remote-components", "ejs:github",
        "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
    ]
'''

new = '''def _phone_socks_alive():
    """Телефон-туннель жив (SOCKS на 127.0.0.1:1080)?"""
    try:
        with socket.create_connection(("127.0.0.1", 1080), timeout=1.5):
            return True
    except OSError:
        return False


def source_flags(url):
    """Только для YouTube: proxy, cookies-совместимые и POT-аргументы.

    Приоритет выхода: телефон-туннель (домашний IP) -> WARP. YouTube флапами
    банит датацентровые IP; домашний адрес стабильно проходит.
    """
    if not is_youtube_url(url):
        return []
    proxy = ("socks5://127.0.0.1:1080"
             if _phone_socks_alive() else "socks5://172.17.0.1:40000")
    return [
        "--proxy", proxy,
        "--impersonate", "firefox",
        "--js-runtimes", "deno:/opt/deno/deno",
        "--remote-components", "ejs:github",
        "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
    ]
'''
assert old in s, 'source_flags anchor not found'
s = s.replace(old, new, 1)
p.write_text(s)
print('feeder patched: phone proxy priority')
