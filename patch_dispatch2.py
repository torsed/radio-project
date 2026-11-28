from pathlib import Path

p = Path('/home/hermes/share/radio-project-bundle/staging/radio-dispatch.py')
s = p.read_text()

# continue -> return: блок обработки одной заявки, не цикл
old = '''                title="YouTube"),
                rid)
            continue
        m = YOUTUBE_RE.search(url)'''
new = '''                title="YouTube"),
                rid)
            return
        m = YOUTUBE_RE.search(url)'''
assert old in s, 'anchor not found'
s = s.replace(old, new, 1)
p.write_text(s)
print('fixed: return')
