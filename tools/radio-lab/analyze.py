"""Measure ICY offset vs decoded test tones, independent of server timestamps."""
import array
import os
if "LAB_LIBS" in os.environ: os.environ["DYLD_LIBRARY_PATH"]=os.environ["LAB_LIBS"]
import json
import statistics
import subprocess
import sys
from pathlib import Path

def analyze(run, count):
    capture = str(run / 'capture.mp3')
    # Capture may start partway through an MP3 frame.
    first = subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_entries', 'packet=pos',
        '-of', 'csv=p=0', '-read_intervals', '%+#1', capture])
    offset = int(first.strip().split(b',')[0])
    pcm = array.array('h', subprocess.check_output([
        'ffmpeg', '-v', 'error', '-i', capture, '-ac', '1', '-ar', '12000',
        '-f', 's16le', '-']))
    if sys.byteorder != 'little':
        pcm.byteswap()
    # Estimate frequency from rising zero crossings over 40 ms every 10 ms.
    segments = []
    for pos in range(0, len(pcm)-480, 120):
        edges = [i for i in range(pos, pos+480) if pcm[i] <= 0 < pcm[i+1]]
        if len(edges) < 5:
            continue
        freq = (len(edges)-1)*12000/(edges[-1]-edges[0])
        idx = round((freq-400)/20)
        if abs(freq-250)<6:
            idx = 0
        elif not (1 <= idx <= 100 and abs(freq-(400+20*idx)) < 9):
            continue
        if not segments or segments[-1][0]!=idx:
            segments.append([idx, pos/12000+0.02, 0])
        segments[-1][2]+=1
    tones = [(i,t) for i,t,n in segments if n>=10]
    labels = [json.loads(row) for row in (run/'titles.jsonl').read_text().splitlines()]
    # ICY may repeat the currently displayed title before the next change.
    labels = [v for j,v in enumerate(labels) if not j or labels[j-1][1]!=v[1]]
    names = [(int(title[4:]),(b-offset)/16000) for b,title in labels if title.startswith('Lab ')]
    expected = list(range(1,count+1))
    print('Audio',len([i for i,t in tones if i]), 'ICY',len(names),'first/last',tones[:2],tones[-2:])
    assert [i for i,t in tones if i][:count]==expected
    assert [i for i,t in names][:count]==expected
    rows = [(i,round(dict(tones)[i],3),round(dict(names)[i],3),
             round(1000*(dict(names)[i]-dict(tones)[i]))) for i in expected]
    ms=[r[-1] for r in rows]
    print('ICY minus audio ms: min, median, max, early',min(ms),statistics.median(ms),max(ms),sum(x<0 for x in ms))
    print(rows[:4])
    if count==100:
        assert len(names)==100 and sum(bool(i) for i,t in tones)==100
        assert [i for i,t in tones if i or tones[0][1]<t<tones[-1][1]].count(0)==0
        q=json.loads((run/'queue.json').read_text())['items']
        assert len(q)==100 and all(t['state']=='done' for t in q)
        streaming = any(t.get("kind") == "youtube" for t in q)
        if streaming:
            assert len({t["stream_id"] for t in q}) == count
            for item in q:
                assert item["stream_attempts"] == 1
                path = run / "events" / (item["stream_id"] + ".jsonl")
                events = [json.loads(row)["event"] for row in path.read_text().splitlines()]
                assert events == ["RESOLVING","START","END"], events
            assert not any(title == "Origin" for _,title in labels)
        (run/'timing.csv').write_text('track,audio_s,icy_s,delta_ms\n'+''.join(','.join(map(str,row))+'\n' for row in rows))
        assert min(ms) >= 0, "title preceded the corresponding audio"
        if streaming:
            # One detection every 10 ms. Require the matching tone to still
            # be audible when the title reaches the listener.
            duration = {i: frames*10 for i,_,frames in segments if frames >= 10}
            for i,_,_,delta in rows:
                assert delta < duration[i], f"late title for {i}: {delta} ms"
            gaps = [round(1000*(b-a))-duration[i]
                    for (i,a),(_,b) in zip(tones,tones[1:]) if i]
            print("Approx. inter-track gaps in ms (median, max):",
                  statistics.median(gaps), max(gaps))

if __name__=='__main__':
    analyze(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv)>2 else 100)
