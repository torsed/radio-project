# Disposable loopback lab. Generated credentials are local to the test directory.
settings.server.socket := true
settings.server.socket.path := "lab.sock"
settings.server.socket.permissions := 384
q = request.queue(id="djs", interactive=false, timeout=30.)
voices = request.queue(id="voice", interactive=false)
seen = ref([])
seq = ref(0)
def event(kind,item,rid) =
  seq := seq() + 1
  filename = "LAB_ROOT/journal/ev_#{int_of_float(time())}_#{seq()}.txt"
  file.write(data="#{kind} item=#{item} rid=#{rid}", "#{filename}.tmp")
  file.move(force=true,"#{filename}.tmp",filename)
end
def push_named(arg) =
  parts = string.split(separator=" ", string.trim(arg))
  item = list.hd(parts)
  uri = string.concat(separator=" ", list.tl(parts))
  known = list.assoc(default=-1,item,seen())
  if known >= 0 then "OK queued #{known} DUP"
  else
    r = request.create(uri)
    rid = request.id(r)
    seen := [(item,rid), ...seen()]
    event("PUSH",item,rid)
    q.push(r)
    "OK queued #{rid}"
  end
end
def play(m) =
  rid = int_of_string(default=-1,list.assoc(default="", "rid",m))
  item = list.assoc(default="",rid,list.map(fun(p) -> (snd(p),fst(p)),seen()))
  if item != "" then event("PLAY",item,rid) end
end
q.on_track(synchronous=true, play)
server.register(namespace="djs",description="Queue a file","push_named",push_named)
def depth(_) = "#{q.length()}" end
server.register(namespace="djs",description="Pending files","length",depth)
radio = fallback(track_sensitive=true,[q,voices,single("LAB_ROOT/rotation.mp3")])
radio = mksafe(radio)
def icecast_song(m) =
  title = list.assoc(default="", "title", m)
  artist = list.assoc(default="", "artist", m)
  fname = list.assoc(default="", "filename", m)
  song = if title != "" then title else artist end
  song = if song != "" or fname == "" then song else path.basename(fname) end
  if song == "" then null else song end
end


# MP3-кодер буферизует звук. ICY-обновление уходит отдельным запросом
# и без компенсации опережало звук на стенде. Не задерживаем сам звук,
# журнал PLAY или историю. При быстром skip отбрасываем устаревшие теги.
icy_revision = ref(0)
icy_last = ref([])
icy_publish = ref(fun (_) -> ())
def stage_icy(m) =
  icy_revision := icy_revision() + 1
  revision = icy_revision()
  if list.length(m) > 0 then
    thread.run(delay=0.50, fun () ->
      if revision == icy_revision() then
        icy_last := m
        publish = icy_publish()
        publish(m)
      end)
  end
  icy_last()
end
radio = metadata.map(update=false, strip=true, insert_missing=false, stage_icy, radio)
radio = source.methods(radio)
icy_publish := fun (m) -> radio.insert_metadata(m)
output.icecast(
  %ffmpeg(format="mp3", %audio(codec="libmp3lame", b="128k", ar=44100)), format="audio/mpeg",
  host="127.0.0.1", port=29800, password="LAB_PASSWORD",
  mount="/live", name="Local lab", public=false, icy_song=icecast_song, radio)
