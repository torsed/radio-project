from pathlib import Path
import shutil

src = '/usr/local/sbin/radio-dispatch.py'
dst = '/home/hermes/share/radio-project-bundle/staging/radio-dispatch.py'
shutil.copyfile(src, dst)

p = Path(dst)
s = p.read_text()

old = '''        # Явная YouTube-ссылка: в очередь уходит исходная ссылка и video_id.
        # Ни закачки, ни yt-dlp -J, ни прямой временной ссылки, ни симлинков,
        # ни валидации/нормализации на этом этапе НЕТ.
        log("direct youtube url (queue-only): " + url[:120])
        m = YOUTUBE_RE.search(url)
        video_id = m.group(1) if m else ""
        yt_title = str(req.get("title") or "").strip()
        yt_artist = str(req.get("artist") or "").strip()
        display_title = " — ".join(x for x in (yt_artist, yt_title) if x)
        if not display_title:
            # Без title/artist build_reply давал бы «Добавил в очередь: «»».
            display_title = ("YouTube " + video_id) if video_id else url
        added = queue_add(
'''

new = '''        # Явная YouTube-ссылка: проверяем доступность аудио ДО постановки
        # в очередь (yt-dlp --simulate, без закачки). YouTube сейчас массово
        # режет извлечение bot-check'ом: заявка часами висела «ждёт
        # обработки», а падала уже на воспроизведении. Честный отказ сразу,
        # с подсказкой рабочих источников.
        log("direct youtube url: " + url[:120])
        if not stream_candidate_playable(url):
            log("direct youtube rejected (bot-check/unavailable): " + url[:120])
            write_result(result_obj(
                ok=False,
                err="ютуб сейчас не отдаёт аудио (антибот-блокировка); "
                    "дай ссылку с rutube/peertube или название текстом",
                title="YouTube"),
                rid)
            continue
        m = YOUTUBE_RE.search(url)
        video_id = m.group(1) if m else ""
        yt_title = str(req.get("title") or "").strip()
        yt_artist = str(req.get("artist") or "").strip()
        display_title = " — ".join(x for x in (yt_artist, yt_title) if x)
        if not display_title:
            # Без title/artist build_reply давал бы «Добавил в очередь: «»».
            display_title = ("YouTube " + video_id) if video_id else url
        added = queue_add(
'''
assert old in s, 'anchor not found'
s = s.replace(old, new, 1)
p.write_text(s)
print('staging patched OK')
